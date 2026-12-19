"""Watcher entry point: ``python -m src.watcher [--once] [--dry-run] [--config PATH]``.

Read-only checks run against a read-only DB session. Findings, check runs and the heartbeat
are written by ``IncidentStore`` on a separate writer pool; ``WatcherNotifier`` sends the
stored incidents to Telegram at the end of each tick.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import os
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from src.infrastructure.logger import get_logger, setup_logging
from src.watcher.checks import ALL_CHECKS
from src.watcher.checks import logs as log_checks
from src.watcher.config import DEFAULT_PATH, ROOT, WatcherConfig, load_watcher_config
from src.watcher.db import PoolReadDB, make_read_pool, make_write_pool
from src.watcher.fixer import Fixer, FixRequests
from src.watcher.notify import NotifyConfig, WatcherNotifier, make_send
from src.watcher.runner import make_context, run_check
from src.watcher.store import IncidentRow, IncidentStore
from src.watcher.types import Check, CheckResult, ReadDB

IST = ZoneInfo("Asia/Kolkata")
DB_DOWN_AFTER_FAILURES = 3
STORE_DOWN_AFTER_FAILURES = 3
ALERT_ERR_CHARS = 200
# Hard stop for one Fixer tick. It runs after the heartbeat, so this bounds how much later the
# next heartbeat can be (heartbeat_dead_s is 90).
FIXER_TIMEOUT_S = 15.0

MakeFixer = Callable[[IncidentStore, WatcherNotifier], Fixer]

log = get_logger("watcher")


async def _connect() -> ReadDB:
    dsn = os.environ.get("DB_URL")
    if not dsn:
        raise RuntimeError("DB_URL environment variable not set")
    return PoolReadDB(await make_read_pool(dsn))


async def _connect_store() -> IncidentStore:
    dsn = os.environ.get("DB_URL")
    if not dsn:
        raise RuntimeError("DB_URL environment variable not set")
    store = IncidentStore(await make_write_pool(dsn))
    log_checks.STATE.bind(store)  # the log scanner and the seen-set persist through the store
    return store


async def run_due(
    cfg: WatcherConfig,
    db: ReadDB,
    checks: Sequence[Check],
    last_run: dict[str, float],
    *,
    force: bool = False,
    clock: Callable[[], float] = time.monotonic,
) -> list[CheckResult]:
    """Run every check whose interval has elapsed (all of them when ``force``), one at a time."""
    now = datetime.now(IST)
    results: list[CheckResult] = []
    for check in checks:
        if cfg.checks.get(check.id, {}).get("enabled") is False:
            continue  # switched off in config (shows as NOT WATCHED), neither OK nor UNKNOWN
        t = clock()
        if not force and t - last_run.get(check.id, -1e12) < check.interval_s:
            continue
        last_run[check.id] = t
        ctx = make_context(now, cfg.checks.get(check.id, {}), cfg.loops)
        results.append(await run_check(check, db, ctx, cfg.check_timeout_s))
    return results


def _err_text(exc: BaseException, timeout_s: float) -> str:
    if isinstance(exc, TimeoutError):
        return f"timeout after {timeout_s:g}s"
    return str(exc) or type(exc).__name__


async def _close(db: Any, timeout_s: float) -> None:
    closer = getattr(db, "close", None)
    if closer is not None:
        try:
            await asyncio.wait_for(closer(), timeout=timeout_s)
        except Exception as exc:  # noqa: BLE001 - closing a dead pool must not stop the loop
            log.warning(
                "watcher_db_close_failed", extra={"ctx": {"err": _err_text(exc, timeout_s)}}
            )
            # A graceful close that hangs on a half-open socket would leak its connections.
            terminate = getattr(db, "terminate", None)
            if terminate is not None:
                try:
                    terminate()
                except Exception as term_exc:  # noqa: BLE001 - _close must never raise
                    log.warning(
                        "watcher_db_terminate_failed", extra={"ctx": {"err": str(term_exc)}}
                    )


def _alert_text(err: str) -> str:
    """Error text for a direct alert: cut on the raw text, then escaped, so no entity is split."""
    err = " ".join(err.split())
    return html.escape(err if len(err) <= ALERT_ERR_CHARS else err[: ALERT_ERR_CHARS - 1] + "…")


async def _close_sender(send: Any, timeout_s: float) -> None:
    """Close the Telegram session if ``send`` has one. Must never raise."""
    closer = getattr(send, "aclose", None)
    if closer is not None:
        try:
            await asyncio.wait_for(closer(), timeout=timeout_s)
        except Exception as exc:  # noqa: BLE001
            log.warning("watcher_sender_close_failed", extra={"ctx": {"err": str(exc)}})


async def _write(
    what: str, coro: Awaitable[Any], cfg: WatcherConfig, errs: list[str], **ctx: Any
) -> Any:
    """Await one store write. A failure is logged and recorded in ``errs``; a timeout re-raises
    so the caller can drop the writer pool and reconnect on the next tick."""
    try:
        return await asyncio.wait_for(coro, timeout=cfg.check_timeout_s)
    except TimeoutError:
        raise
    except Exception as exc:  # noqa: BLE001 - a store failure must never kill the loop
        err = _err_text(exc, cfg.check_timeout_s)
        errs.append(err)
        log.warning("watcher_store_failed", extra={"ctx": {"op": what, "err": err, **ctx}})
        return None


async def _persist(
    store: IncidentStore,
    results: Sequence[CheckResult],
    cfg: WatcherConfig,
    now: datetime,
    resolved_out: list[IncidentRow] | None = None,
    stored_out: set[str] | None = None,
) -> list[str]:
    """Write each result: upsert findings, count clean runs, record the run, then the heartbeat.

    Every write is isolated, so one bad finding cannot abort the rest of its check. A failed
    upsert still leaves its key in ``result.findings``, so ``resolve_absent`` cannot count it as
    absent. Returns the error texts; the heartbeat is skipped when there are any, so a store
    that cannot write shows as "watcher down" rather than ALIVE. Rows that resolved are appended
    to ``resolved_out`` as they happen, so a later failed write cannot lose them.
    """
    errs: list[str] = []
    for r in results:
        errs_before = len(errs)
        for f in r.findings:
            await _write("upsert", store.upsert(f, now), cfg, errs, key=f.dedup_key)
        resolved = await _write(
            "resolve_absent",
            store.resolve_absent(r, now, cfg.clear_after_runs),
            cfg,
            errs,
            check_id=r.check_id,
        )
        for row in resolved or []:
            # A run that did not really look (gate closed, engine dead) resolves silently.
            if resolved_out is not None and r.judged:
                resolved_out.append(row)
            log.info(
                "watcher_incident_resolved",
                extra={"ctx": {"key": row.dedup_key, "judged": r.judged}},
            )
        await _write("record_run", store.record_run(r, now), cfg, errs, check_id=r.check_id)
        if stored_out is not None and len(errs) == errs_before:
            stored_out.add(r.check_id)  # every write of this check succeeded
    if not errs:
        await _write("heartbeat", store.heartbeat(now), cfg, errs)
    return errs


async def _fix_tick(fixer: Fixer, now: datetime) -> None:
    """One Fixer tick. Its failure or timeout is logged and stops nothing; cancellation passes."""
    try:
        await asyncio.wait_for(fixer.tick(now), timeout=FIXER_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - fix requests must never stop checks or alerts
        log.warning("watcher_fixer_failed", extra={"ctx": {"err": _err_text(exc, FIXER_TIMEOUT_S)}})


def _make_fixer(cfg: WatcherConfig, config_path: Path) -> MakeFixer:
    def make(store: IncidentStore, notifier: WatcherNotifier) -> Fixer:
        return Fixer(
            store,
            FixRequests(store.pool),
            cfg,
            notifier,
            time.monotonic,
            reload=lambda: load_watcher_config(config_path),
        )

    return make


async def _commit_checks(checks: Sequence[Check], cfg: WatcherConfig, stored: set[str]) -> None:
    """Tell checks that keep staged state (the log seen-set) their findings are now stored.

    Only a check that ran THIS tick and whose own writes all succeeded (``stored``) commits; every
    other check drops what it had staged, so a set left over from a failed or skipped tick can
    never be learned by a later tick's unrelated success."""
    errs: list[str] = []
    for c in checks:
        if getattr(c, "commit", None) is None:
            continue
        if c.id in stored:
            await _write("commit", c.commit(), cfg, errs, check_id=c.id)  # type: ignore[attr-defined]
        else:
            c.discard()  # type: ignore[attr-defined]


async def run_loop(
    cfg: WatcherConfig,
    *,
    connect: Callable[[], Awaitable[ReadDB]],
    send: Callable[[str], Awaitable[bool]],
    checks: Sequence[Check],
    connect_store: Callable[[], Awaitable[IncidentStore]] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    max_ticks: int | None = None,
    make_fixer: MakeFixer | None = None,
) -> None:
    """Every ``tick_s``: ensure the DB is reachable, run the due checks, store the results.

    ``connect_store`` is None only in tests that exercise the DB-down path; ``_amain`` always
    passes it, so a real run always writes. ``make_fixer`` adds the fix-request step after a
    cleanly stored tick.
    """
    db: ReadDB | None = None
    store: IncidentStore | None = None
    failures = 0
    alerted = False
    store_failures = 0
    store_alerted = False
    last_run: dict[str, float] = {}
    ticks = 0
    ncfg = NotifyConfig.from_dict(cfg.notify, cfg.check_timeout_s)
    notifier: WatcherNotifier | None = None
    fixer: Fixer | None = None
    resolved_pending: list[IncidentRow] = []  # resolved rows not yet handed to the notifier
    try:
        while max_ticks is None or ticks < max_ticks:
            ticks += 1
            try:
                # Bounded: a half-open TCP connection must count as a failure, not hang the loop.
                # The probe runs after a fresh connect too, so only a working query clears the streak.
                if db is None:
                    db = await asyncio.wait_for(connect(), timeout=cfg.check_timeout_s)
                await asyncio.wait_for(db.fetch("SELECT 1"), timeout=cfg.check_timeout_s)
            except Exception as exc:  # noqa: BLE001 - any DB failure or timeout counts toward the streak
                err = _err_text(exc, cfg.check_timeout_s)
                old, db = db, None  # clear first so the finally block cannot double-close
                await _close(old, cfg.check_timeout_s)
                failures += 1
                log.warning(
                    "watcher_db_unreachable", extra={"ctx": {"failures": failures, "err": err}}
                )
                if failures >= DB_DOWN_AFTER_FAILURES and not alerted:
                    alerted = await send(
                        f"ASHWAX WATCHER SYSTEM watcher cannot read DB: {_alert_text(err)}"
                    )
            else:
                failures = 0
                alerted = False
                results = await run_due(cfg, db, checks, last_run)
                log.info("watcher_tick", extra={"ctx": {"ran": len(results)}})
                now = datetime.now(IST)
                store_err: str | None = None
                try:
                    if store is None and connect_store is not None:
                        store = await asyncio.wait_for(connect_store(), timeout=cfg.check_timeout_s)
                    if store is not None:
                        stored: set[str] = set()
                        errs = await _persist(store, results, cfg, now, resolved_pending, stored)
                        store_err = errs[0] if errs else None
                        await _commit_checks(checks, cfg, stored)
                        if notifier is None:
                            notifier = WatcherNotifier(store, send, ncfg)
                        notifier.store = store  # a rebuilt writer pool replaces the old one
                        batch = list(resolved_pending)
                        resolved_pending.clear()  # the notifier owns them from here
                        n_checks = sum(
                            1
                            for c in checks
                            if cfg.checks.get(c.id, {}).get("enabled") is not False
                        )
                        await notifier.flush(now, batch, n_checks)
                        if make_fixer is not None and store_err is None:
                            try:
                                if fixer is None:
                                    fixer = make_fixer(store, notifier)
                                elif fixer.store is not store:
                                    fixer.store, fixer.writer = store, FixRequests(store.pool)
                            except Exception as exc:  # noqa: BLE001 - checks must keep running
                                log.warning(
                                    "watcher_fixer_unavailable", extra={"ctx": {"err": repr(exc)}}
                                )
                            else:
                                await _fix_tick(fixer, now)
                except Exception as exc:  # noqa: BLE001 - a store failure must never kill the loop
                    store_err = _err_text(exc, cfg.check_timeout_s)
                    log.warning("watcher_store_unavailable", extra={"ctx": {"err": store_err}})
                    # Only a timeout means the writer pool may be wedged: rebuild it next tick.
                    if isinstance(exc, TimeoutError) and store is not None:
                        dead, store = store, None
                        await _close(dead, cfg.check_timeout_s)
                # Same streak logic as DB-down: one direct alert per streak, re-armed by a clean tick.
                if store_err is None:
                    store_failures = 0
                    store_alerted = False
                else:
                    store_failures += 1
                    if store_failures >= STORE_DOWN_AFTER_FAILURES and not store_alerted:
                        store_alerted = await send(
                            f"ASHWAX WATCHER SYSTEM watcher cannot write incidents: {_alert_text(store_err)}"
                        )
            await sleep(cfg.tick_s)
    finally:
        await _close(db, cfg.check_timeout_s)
        await _close(store, cfg.check_timeout_s)
        await _close_sender(send, cfg.check_timeout_s)


def _print_results(results: Sequence[CheckResult]) -> None:
    for r in results:
        print(f"check|{r.check_id}|{r.group}|{r.status}|{r.duration_ms}ms|{r.detail}")
        for f in r.findings:
            print(f"finding|{f.severity}|{f.mode}|{f.check_id}|{f.subject}|{f.message}")
    n_findings = sum(len(r.findings) for r in results)
    print(f"watcher dry-run | {len(results)} checks | {n_findings} findings")


async def _dry_run(cfg: WatcherConfig) -> int:
    print(
        "watcher dry-run | watcher enabled"
        if cfg.enabled
        else "watcher dry-run | watcher DISABLED (enabled=false in config/watcher.json); "
        "running every check anyway"
    )
    try:
        db = await asyncio.wait_for(_connect(), timeout=cfg.check_timeout_s)
    except Exception as exc:  # noqa: BLE001
        print(f"watcher dry-run | cannot read DB: {_err_text(exc, cfg.check_timeout_s)}")
        return 1
    try:
        _print_results(await run_due(cfg, db, ALL_CHECKS, {}, force=True))
    finally:
        await _close(db, cfg.check_timeout_s)
    return 0


async def _amain(cfg: WatcherConfig, once: bool, config_path: Path) -> int:
    await run_loop(
        cfg,
        connect=_connect,
        connect_store=_connect_store,
        send=make_send(),
        checks=ALL_CHECKS,
        max_ticks=1 if once else None,
        make_fixer=_make_fixer(cfg, config_path),
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m src.watcher", description="AshwaX read-only watcher"
    )
    ap.add_argument("--once", action="store_true", help="run one tick and exit")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="run every check once, print findings, write and send nothing",
    )
    ap.add_argument("--config", type=Path, default=DEFAULT_PATH, help="path to watcher.json")
    args = ap.parse_args(argv)

    load_dotenv(ROOT / ".env")
    setup_logging("watcher")
    try:
        cfg = load_watcher_config(args.config)
    except ValueError as exc:
        log.error("watcher_config_invalid", extra={"ctx": {"err": str(exc)}})
        return 2
    if args.dry_run:  # reads only, writes and sends nothing: allowed while switched off
        try:
            return asyncio.run(_dry_run(cfg))
        except KeyboardInterrupt:
            return 0
    if not cfg.enabled:
        log.info("watcher_disabled")
        return 0
    try:
        return asyncio.run(_amain(cfg, args.once, args.config))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
