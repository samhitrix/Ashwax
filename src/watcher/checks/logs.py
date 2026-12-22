"""Log checks (read-only): error bursts, one fault repeating, a never-seen fault, unparseable
Telegram markup and broker token rejections, all read from the engine's daily log through one
shared ``LogScanner`` (``src.watcher.logscan``).

Only finished events are used (``window(..., include_pending=False)``): a traceback still being
written carries a provisional signature, and acting on it would alert twice on one fault. Every
check puts signatures, counts and the window in its evidence, never a raw log line: log text can
carry secrets. A scanner failure raises, which ``run_check`` reports as UNKNOWN.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections import Counter
from datetime import date, time, timedelta
from pathlib import Path
from typing import Any

from src.watcher.checks._common import Rows
from src.watcher.config import ROOT
from src.watcher.logscan import LogEvent, LogScanner, StateStore
from src.watcher.types import CheckContext, Finding, ReadDB

# WATCHER_LOG_DIR lets a checkout without its own logs/ (a worktree) read another one.
LOG_DIR = Path(os.environ.get("WATCHER_LOG_DIR") or ROOT / "logs")
SEEN_KEY = "logs_seen"
_RETAIN_MIN = 60
_ERRORS = frozenset({"ERROR", "CRITICAL"})
_WARN_UP = frozenset({"WARNING", "ERROR", "CRITICAL"})
_TELEGRAM_LEVELS = frozenset({"WARNING", "ERROR"})
_TELEGRAM_MARKER = "can't parse entities"
# The broker rejects the previous day's token every night until the engine renews it (about
# 04:30 to 06:45 on the logs read for this check); judged only from this time on a trading day.
_AUTH_FROM = time(7, 15)
_AUTH_UNTIL = time(15, 45)


class LateState:
    """get/set_state for the log checks and the scanner.

    The writer store is connected only after the first checks have run. Until ``bind`` writes are
    held in memory and flushed with the first write after it, so nothing raises and nothing is
    lost; reads see held values first, then the store."""

    def __init__(self) -> None:
        self._store: StateStore | None = None
        self._held: dict[str, str] = {}

    def bind(self, store: StateStore) -> None:
        self._store = store

    async def get_state(self, key: str) -> str | None:
        if key in self._held:
            return self._held[key]
        return None if self._store is None else await self._store.get_state(key)

    async def set_state(self, key: str, value: str) -> None:
        if self._store is None:
            self._held[key] = value
            return
        held, self._held = self._held, {}
        for k, v in held.items():
            if k != key:
                await self._store.set_state(k, v)
        await self._store.set_state(key, value)


STATE = LateState()
SCANNER = LogScanner(LOG_DIR, STATE, window_minutes=_RETAIN_MIN)


def _row(e: LogEvent) -> dict[str, Any]:
    return {"ts": e.ts.isoformat(), "level": e.level, "signature": e.signature}


def _top(events: list[dict[str, Any]], n: int = 3) -> list[dict[str, Any]]:
    return [
        {"signature": s, "count": c}
        for s, c in Counter(e["signature"] for e in events).most_common(n)
    ]


class _LogCheck:
    group = "logs"
    interval_s = 60

    def __init__(self, scanner: LogScanner) -> None:
        self._scanner = scanner

    def _finding(
        self, severity: Any, subject: str, message: str, evidence: dict[str, Any]
    ) -> Finding:
        return Finding(
            check_id=self.id,  # type: ignore[attr-defined]
            severity=severity,
            mode="system",
            subject=subject,
            message=message,
            evidence=evidence,
        )

    async def _events(
        self, ctx: CheckContext, minutes: int, levels: frozenset[str] = _ERRORS
    ) -> list[LogEvent]:
        # A missing log folder (wrong path) must not read as "no errors": UNKNOWN via run_check.
        # A missing file for today is normal (fresh day) and is left to the scanner.
        log_dir = getattr(self._scanner, "log_dir", None)
        if log_dir is not None and not await asyncio.to_thread(Path(log_dir).is_dir):
            raise FileNotFoundError(f"log directory not found: {log_dir}")
        await self._scanner.scan(ctx.now)
        return self._scanner.window(minutes, levels, include_pending=False)


class ErrorBurst(_LogCheck):
    """More than ``per_5min`` ERROR/CRITICAL events in 5 minutes, all signatures together."""

    id = "logs.error_burst"

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        return {"events": [_row(e) for e in await self._events(ctx, 5)]}

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        limit = ctx.cfg["per_5min"]
        events = data["events"]
        n = len(events)
        if n <= limit:
            return []
        top = _top(events)
        severity = "P1" if ctx.in_session and n >= 5 * limit else "P2"
        return [
            self._finding(
                severity,
                "log:error_burst",
                f"SYSTEM {n} error log events in the last 5 min (limit {limit}); "
                f"most frequent: {top[0]['signature']} x{top[0]['count']}",
                {"count": n, "window_min": 5, "limit": limit, "top": top},
            )
        ]


class RepeatException(_LogCheck):
    """One signature repeated ``count`` times within ``window_min`` minutes."""

    id = "logs.repeat_exception"

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        return {"events": [_row(e) for e in await self._events(ctx, ctx.cfg["window_min"])]}

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        need, window = ctx.cfg["count"], ctx.cfg["window_min"]
        counts = Counter(e["signature"] for e in data["events"])
        return [
            self._finding(
                "P2",
                f"log:{sig}",
                f"SYSTEM the same error repeated {n} times in {window} min: {sig}",
                {"signature": sig, "count": n, "window_min": window},
            )
            for sig, n in counts.items()
            if n >= need
        ]


class NewException(_LogCheck):
    """A signature that is not in the stored seen-set. The set lives in ``watcher_state`` key
    ``logs_seen`` as ``{signature: last_seen_date}``, pruned by ``lookback_days`` and capped at
    ``max_seen``. The first run only learns the set. ``fetch`` works out the new set and stages it
    (so ``evaluate`` stays pure); ``commit`` makes it count and stores it, and the runner calls
    it only after the run's findings were written. A failed write therefore re-reports the same
    signature next run instead of losing it."""

    id = "logs.new_exception"
    interval_s = 120

    def __init__(self, scanner: LogScanner, state: StateStore) -> None:
        super().__init__(scanner)
        self._state = state
        self._seen: dict[str, str] | None = None  # in-memory copy once committed
        self._staged: tuple[dict[str, str], bool] | None = None  # (new set, must be stored)

    async def _load(self, db: ReadDB) -> dict[str, str] | None:
        if self._seen is not None:
            return self._seen
        rows = await db.fetch("SELECT value FROM watcher_state WHERE key = $1", SEEN_KEY)
        if not rows:
            return None
        try:
            raw = json.loads(rows[0]["value"])
            return {str(k): str(v) for k, v in raw.items()}
        except (ValueError, AttributeError):
            return None  # unreadable: learn again rather than alert on everything

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        self._staged = None  # a run that fails below must not leave an older set to be committed
        events = await self._events(ctx, _RETAIN_MIN)
        stored = await self._load(db)
        first = stored is None
        seen: dict[str, str] = {} if stored is None else dict(stored)
        today = ctx.now.date()
        new: dict[str, dict[str, Any]] = {}
        changed = first
        for e in events:
            if e.signature not in seen:
                row = new.setdefault(
                    e.signature,
                    {"signature": e.signature, "count": 0, "first_ts": e.ts.isoformat()},
                )
                row["count"] += 1
            if seen.get(e.signature) != today.isoformat():
                seen[e.signature] = today.isoformat()
                changed = True
        kept = self._prune(seen, today, ctx.cfg["lookback_days"], ctx.cfg["max_seen"])
        self._staged = (kept, changed or len(kept) != len(seen))
        return {"events": [] if first else list(new.values())}

    def discard(self) -> None:
        """Drop a staged set that was not committed (its run was not stored, or did not run)."""
        self._staged = None

    async def commit(self) -> None:
        """Make the staged set count and store it. Called after the run's findings are written."""
        if self._staged is None:
            return
        kept, store = self._staged
        if store:
            await self._state.set_state(SEEN_KEY, json.dumps(kept, sort_keys=True))
        self._seen = kept
        self._staged = None

    @staticmethod
    def _prune(
        seen: dict[str, str], today: date, lookback_days: int, max_seen: int
    ) -> dict[str, str]:
        floor = (today - timedelta(days=lookback_days)).isoformat()
        live = {k: v for k, v in seen.items() if v >= floor}  # ISO dates compare as text
        if len(live) > max_seen:
            newest = sorted(live.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)[:max_seen]
            live = dict(newest)
        return live

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        return [
            self._finding(
                "P3",
                f"log:{e['signature']}",
                f"SYSTEM new kind of error in the log (never seen in {ctx.cfg['lookback_days']} "
                f"days): {e['signature']}",
                {"signature": e["signature"], "count": e["count"], "first_ts": e["first_ts"]},
            )
            for e in data["events"]
        ]


class TelegramParse(_LogCheck):
    """An ERROR or WARNING event saying Telegram could not parse the message's markup."""

    id = "logs.telegram_parse"
    interval_s = 300

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        events = await self._events(ctx, ctx.cfg["window_min"], _TELEGRAM_LEVELS)
        return {"events": [_row(e) for e in events if _TELEGRAM_MARKER in e.text.lower()]}

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        events = data["events"]
        if not events:
            return []
        window = ctx.cfg["window_min"]
        return [
            self._finding(
                "P3",
                "log:telegram_parse",
                f"SYSTEM {len(events)} Telegram message(s) rejected as unparseable in the last "
                f"{window} min (bad markup in a notification)",
                {"count": len(events), "window_min": window, "signature": events[-1]["signature"]},
            )
        ]


class BrokerAuth(_LogCheck):
    """The broker SDK's token rejection text (``pattern``) repeated ``count`` times in
    ``window_min``. Judged only on a trading day from 07:15 to 15:45: the nightly token renewal
    window logs the same text by design. P1 in session from 20 hits."""

    id = "logs.broker_auth"

    def _judged(self, ctx: CheckContext) -> bool:
        return ctx.trading_day and _AUTH_FROM <= ctx.now.time() <= _AUTH_UNTIL

    def judged(self, data: Rows, ctx: CheckContext) -> bool:
        return self._judged(ctx)

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        if not self._judged(ctx):
            return {}
        pat = ctx.cfg["pattern"]
        events = await self._events(ctx, ctx.cfg["window_min"], _WARN_UP)
        return {"events": [_row(e) for e in events if pat in e.text]}

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        if not self._judged(ctx):
            return []
        events = data.get("events", [])
        n = len(events)
        if n < ctx.cfg["count"]:
            return []
        window = ctx.cfg["window_min"]
        severity = "P1" if ctx.in_session and n >= 20 else "P2"
        return [
            self._finding(
                severity,
                "log:broker_auth",
                f"SYSTEM the broker rejected the access token {n} times in the last {window} min",
                {"count": n, "window_min": window, "signature": events[-1]["signature"]},
            )
        ]


_STRATEGY_FIELD = re.compile(r"strategy=([A-Za-z0-9_]+)")
# Fault wording the engine logs when a strategy is stopped by the SYSTEM (no LLM answer, no bars),
# never by the market: a desk with no candidates is normal and is not listed. Each row is
# (text that must be in the log line, plain-English reason, strategy when the line names none).
_BLOCK_FAULTS: tuple[tuple[str, str, str], ...] = (
    (
        "g9_no_verdict",
        "no LLM provider answered (G9 gate needs one): add an API key to .env, INSTALL.md section 7",
        "",
    ),
    (
        "reason=no_llm_provider",
        "no LLM provider is configured: add an API key to .env, INSTALL.md section 7",
        "llm_intraday_agent",
    ),
    (
        "reason=no_intraday_data",
        "it has no intraday price bars to work from",
        "llm_intraday_agent",
    ),
)


class StrategyBlocked(_LogCheck):
    """A strategy that cannot trade because of a system fault (see ``_BLOCK_FAULTS``), seen
    ``count`` times in ``window_min`` minutes. One finding per (strategy, reason), cleared when
    the log stops saying it. Judged only in session on a trading day. The engine already raises
    its own "no entry" alert for a missed entry window, so that is not repeated here."""

    id = "logs.strategy_blocked"

    def judged(self, data: Rows, ctx: CheckContext) -> bool:
        return ctx.in_session

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        if not ctx.in_session:
            return {}
        hits: list[dict[str, Any]] = []
        for e in await self._events(ctx, ctx.cfg["window_min"], _WARN_UP):
            for marker, reason, default_strategy in _BLOCK_FAULTS:
                if marker in e.text:
                    found = _STRATEGY_FIELD.search(e.text)
                    strategy = found.group(1) if found else default_strategy or "a strategy"
                    hits.append({"strategy": strategy, "reason": reason, "ts": e.ts.isoformat()})
                    break
        return {"events": hits}

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        if not ctx.in_session:
            return []
        counts = Counter((h["strategy"], h["reason"]) for h in data.get("events", []))
        window = ctx.cfg["window_min"]
        return [
            self._finding(
                "P2",
                f"strategy_blocked:{strategy}:{reason[:24]}",
                f"SYSTEM {strategy} cannot trade right now: {reason}",
                {"strategy": strategy, "count": n, "window_min": window},
            )
            for (strategy, reason), n in counts.items()
            if n >= ctx.cfg["count"]
        ]


__all__ = [
    "StrategyBlocked",
    "BrokerAuth",
    "ErrorBurst",
    "LateState",
    "NewException",
    "RepeatException",
    "SCANNER",
    "STATE",
    "TelegramParse",
]
