"""Daily trade review job: runs scripts/reports/daily_trade_review.py once per trading day after
the close and sends its headline to Telegram and the dashboard Alerts tab (the design notes).

Read-only and report-only: it places no orders and changes no setting. The script runs as a
subprocess so its DB work never blocks the event loop. The sent date is kept in
logs/trade_review.json so a restart does not send it twice (the notifier also dedupes on the key).
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "reports" / "daily_trade_review.py"
STATE = ROOT / "logs" / "trade_review.json"
RUN_TIMEOUT_S = 180
_IST = ZoneInfo("Asia/Kolkata")
_log = logging.getLogger(__name__)


def _sent_date() -> str:
    try:
        return str(json.loads(STATE.read_text(encoding="utf-8")).get("sent_date", ""))
    except Exception:
        return ""


def _run_review(day: date) -> dict[str, Any]:
    proc = subprocess.run(  # noqa: S603 -- fixed interpreter + repo script, no external input
        [sys.executable, str(SCRIPT), "--date", day.isoformat()],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=RUN_TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"rc={proc.returncode} stderr={proc.stderr[-500:]}")
    summary: dict[str, Any] = json.loads(
        (ROOT / "logs" / "reviews" / f"{day.isoformat()}.json").read_text(encoding="utf-8")
    )
    return summary


async def trade_review_loop(shared: dict[str, Any], stop: asyncio.Event) -> None:
    """Once per trading day, from the configured time (market_hours.json schedules.trade_review)."""
    from src.market import sessions
    from src.market.calendar import is_trading_day
    from src.notifications import EventKind, get_notifier, notify
    from src.notifications.config import load_notification_config

    try:  # past the notifier's 60 s startup quiet window
        await asyncio.wait_for(stop.wait(), timeout=90.0)
        return
    except TimeoutError:
        pass
    while not stop.is_set():
        try:
            now = datetime.now(_IST)
            cfg = load_notification_config()
            if (
                get_notifier() is not None
                and cfg.event_enabled("trade_review")
                and is_trading_day(now.date())
                and now.time() >= sessions.schedule_time("trade_review")
                and _sent_date() != now.date().isoformat()
            ):
                summary = await asyncio.to_thread(_run_review, now.date())
                notify(
                    EventKind.TRADE_REVIEW,
                    is_paper=True,  # filler: the message carries paper and live apart
                    dedupe_key=f"trade_review:{now.date().isoformat()}",
                    **summary,
                )
                STATE.parent.mkdir(parents=True, exist_ok=True)
                STATE.write_text(
                    json.dumps({"sent_date": now.date().isoformat()}), encoding="utf-8"
                )
                _log.info("trade_review_sent date=%s", now.date().isoformat())
        except Exception as exc:  # never kill the service; retried after a longer pause
            _log.error("trade_review_err err=%s: %s", type(exc).__name__, exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=1800.0)
                return
            except TimeoutError:
                continue
        try:
            await asyncio.wait_for(stop.wait(), timeout=300.0)
            return
        except TimeoutError:
            pass
