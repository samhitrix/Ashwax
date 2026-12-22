"""Keep a Windows PC from sleeping under the engine, and say so when it slept anyway.

Why: a service has nobody at the keyboard, so Windows' idle timer suspends the PC. Every
thread of every process stops at once (supervisor heartbeat holes of hours, entry windows
missed, orchestrator "hung" for 3 h on wake). Two defences:

* ``keep_system_awake`` asks Windows not to idle-sleep while the launcher runs. It does NOT
  stop lid-close, a manual Sleep or a forced hibernate; those are powercfg settings
  (INSTALL.md 11.4).
* ``resume_gap_s`` / ``write_resume_event`` let the launcher notice that the wall clock jumped
  and record how much market time was lost, for the Telegram message and the Alerts tab.

Nothing here raises into the caller.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

_LOG = logging.getLogger(__name__)
_IST = ZoneInfo("Asia/Kolkata")

# SetThreadExecutionState flags (winbase.h)
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

# A loop that polls every 2 s and finds more than this much wall-clock time passed between two
# iterations was frozen (suspended); anything shorter is ordinary scheduling delay.
RESUME_GAP_THRESHOLD_S = 60.0
# The orchestrator only reports a resume that just happened, not a stale file from yesterday.
EVENT_MAX_AGE_S = 600.0
EVENT_FILE_NAME = "last_resume.json"


def keep_system_awake(stop: threading.Event | None = None) -> threading.Thread | None:
    """Hold ES_SYSTEM_REQUIRED for the life of the process (Windows only).

    The execution state belongs to the calling *thread*, so a dedicated daemon thread sets it
    and then waits; when that thread ends, Windows drops the request. Returns the thread, or
    None when not on Windows or the call failed (logged, never raised).
    """
    if sys.platform != "win32":
        return None
    done = stop or threading.Event()
    ready = threading.Event()
    result: list[bool] = []

    def _hold() -> None:
        try:
            import ctypes

            prev = ctypes.windll.kernel32.SetThreadExecutionState(  # type: ignore[attr-defined]
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED
            )
            result.append(prev != 0)  # 0 means the call failed
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("keep_awake_failed | %s", repr(exc)[:160])
            result.append(False)
        finally:
            ready.set()
        if result and result[0]:
            done.wait()
            with contextlib.suppress(Exception):
                import ctypes

                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)  # type: ignore[attr-defined]

    t = threading.Thread(target=_hold, name="keep_awake", daemon=True)
    t.start()
    ready.wait(timeout=5)
    return t if result and result[0] else None


def resume_gap_s(prev_wall: float, now_wall: float) -> float | None:
    """Seconds the process was frozen between two wall-clock samples, or None when the gap is
    ordinary (or the clock went backwards, e.g. an NTP step)."""
    gap = now_wall - prev_wall
    return gap if gap > RESUME_GAP_THRESHOLD_S else None


def market_minutes_missed(start: datetime, end: datetime) -> int:
    """Minutes of regular NSE session (trading days only) that fall inside [start, end]."""
    from src.market import sessions  # noqa: PLC0415
    from src.market.calendar import is_trading_day  # noqa: PLC0415

    start, end = start.astimezone(_IST), end.astimezone(_IST)
    total = 0.0
    day: date = start.date()
    while day <= end.date():
        if is_trading_day(day):
            opens = datetime.combine(day, sessions.regular_open(), tzinfo=_IST)
            closes = datetime.combine(day, sessions.regular_close(), tzinfo=_IST)
            lo, hi = max(start, opens), min(end, closes)
            if hi > lo:
                total += (hi - lo).total_seconds()
        day += timedelta(days=1)
    return int(total // 60)


def resume_message(start: datetime, end: datetime, market_min: int) -> str:
    """The plain-English alert text (Telegram and Alerts tab)."""
    start, end = start.astimezone(_IST), end.astimezone(_IST)
    gap_min = int((end - start).total_seconds() // 60)
    lost = (
        f"{market_min} min of that was market hours: entries scheduled then were missed."
        if market_min
        else "None of it was market hours."
    )
    return (
        f"ASHWAX: this PC was asleep {start:%d %b %H:%M} to {end:%d %b %H:%M} ({gap_min} min). "
        f"{lost} The engine was restarted. Stop it sleeping: INSTALL.md section 11.4."
    )


def write_resume_event(log_dir: Path, start: datetime, end: datetime, market_min: int) -> None:
    """Record the latest resume so the restarted orchestrator can show it on the Alerts tab."""
    try:
        payload = {
            "slept_from": start.astimezone(_IST).isoformat(),
            "woke_at": end.astimezone(_IST).isoformat(),
            "market_minutes_missed": market_min,
            "message": resume_message(start, end, market_min),
        }
        (log_dir / EVENT_FILE_NAME).write_text(json.dumps(payload), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("resume_event_write_failed | %s", repr(exc)[:160])


def read_recent_resume_event(log_dir: Path, now: datetime | None = None) -> str | None:
    """The resume message if the PC woke within ``EVENT_MAX_AGE_S``, else None."""
    try:
        raw = json.loads((log_dir / EVENT_FILE_NAME).read_text(encoding="utf-8"))
        woke = datetime.fromisoformat(raw["woke_at"])
        age = ((now or datetime.now(_IST)) - woke).total_seconds()
        return str(raw["message"]) if 0 <= age <= EVENT_MAX_AGE_S else None
    except Exception:  # noqa: BLE001 - no file or unreadable: nothing to report
        return None
