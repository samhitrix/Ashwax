"""Run one check with a timeout. A check that cannot run is UNKNOWN, never OK."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

from src.infrastructure.logger import get_logger
from src.market.calendar import is_trading_day
from src.market.sessions import is_regular_session
from src.watcher.types import Check, CheckContext, CheckResult, Finding, ReadDB

log = get_logger("watcher.runner")


async def run_check(check: Check, db: ReadDB, ctx: CheckContext, timeout_s: float) -> CheckResult:
    """Fetch then evaluate. Any exception or timeout yields status UNKNOWN plus one P2 system finding."""
    t0 = time.monotonic()

    def _ms() -> int:
        return int((time.monotonic() - t0) * 1000)

    try:
        data = await asyncio.wait_for(check.fetch(db, ctx), timeout=timeout_s)
        findings = check.evaluate(data, ctx)
        judged_fn = getattr(check, "judged", None)
        judged = True if judged_fn is None else bool(judged_fn(data, ctx))
    except TimeoutError:
        err = f"timeout after {timeout_s:g}s"
    except Exception as exc:  # noqa: BLE001 - any failure to run is UNKNOWN by design
        err = str(exc) or type(exc).__name__
    else:
        return CheckResult(
            check_id=check.id,
            group=check.group,
            status="FINDING" if findings else "OK",
            findings=list(findings),
            duration_ms=_ms(),
            judged=judged,
        )

    log.warning("check_unknown", extra={"ctx": {"check_id": check.id, "err": err}})
    finding = Finding(
        check_id=check.id,
        severity="P2",
        mode="system",
        subject=f"unknown:{check.id}",
        message=f"SYSTEM check {check.id} cannot run: {err}",
        evidence={"error": err},
    )
    return CheckResult(
        check_id=check.id,
        group=check.group,
        status="UNKNOWN",
        findings=[finding],
        duration_ms=_ms(),
        detail=err,
    )


def make_context(
    now: datetime, check_cfg: dict[str, Any], loops: dict[str, Any] | None = None
) -> CheckContext:
    """Build the per-check context. ``now`` must be tz-aware (Asia/Kolkata)."""
    trading_day = is_trading_day(now.date())
    return CheckContext(
        now=now,
        trading_day=trading_day,
        in_session=trading_day and is_regular_session(now),
        cfg=check_cfg,
        loops=loops or {},
    )
