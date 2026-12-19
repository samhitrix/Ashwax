"""Daily SMA445 band reference book, logged only (the design notes).

Once per trading day, after the EOD daily-candle download is done, run
a research script (a subprocess, so its pandas/DB work never blocks the
event loop), read its JSON result and log a summary. Not sent to Telegram. Gated by the
"sma445_band_portfolio" registry entry (enabled=false stops it). The book itself places no
orders; it is rebuilt from ohlcv_candles on every run. The sent date is kept in
logs/sma445_band_daily.json so a restart does not rebuild.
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
SCRIPT = ROOT / "scripts" / "research" / "sma445_band_forward.py"
RESULT = ROOT / "data" / "research" / "sma445_band_forward.json"
STATE = ROOT / "logs" / "sma445_band_daily.json"
STRATEGY = "sma445_band_portfolio"
RUN_TIMEOUT_S = 900
_IST = ZoneInfo("Asia/Kolkata")
_log = logging.getLogger(__name__)


def build_payload(report: dict[str, Any], today: date) -> dict[str, Any]:
    """Turn the forward script's JSON into the Telegram payload (fills dated ``last_bar``)."""
    last = report.get("last_bar") or ""
    bench = report.get("benchmarks") or {}
    trades = report.get("trades") or []
    return {
        "start": report.get("start"),
        "last_bar": last,
        "stale": last != today.isoformat(),
        "rule_total_pct": (report.get("rule") or {}).get("total_pct"),
        "nifty_total_pct": (bench.get("nifty50") or {}).get("total_pct"),
        "ew_total_pct": (bench.get("equal_weight_same_stocks") or {}).get("total_pct"),
        "open_positions": report.get("open_positions") or [],
        "bought_today": [p for p in report.get("open_positions") or [] if p["entry_date"] == last],
        "closed_today": [t for t in trades if t.get("exit_date") == last],
        "next_open_buys": report.get("next_open_buys") or [],
        "next_open_sells": report.get("next_open_sells") or [],
        "slots": 20,
    }


def _sent_date() -> str:
    try:
        return str(json.loads(STATE.read_text(encoding="utf-8")).get("sent_date", ""))
    except (OSError, ValueError):
        return ""


def _run_forward() -> dict[str, Any]:
    proc = subprocess.run(  # noqa: S603 -- fixed interpreter + repo script, no external input
        [sys.executable, str(SCRIPT)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=RUN_TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"rc={proc.returncode} stderr={proc.stderr[-500:]}")
    report: dict[str, Any] = json.loads(RESULT.read_text(encoding="utf-8"))
    return report


async def sma445_band_daily_loop(shared: dict[str, Any], stop: asyncio.Event) -> None:
    """Rebuild the reference band book once per trading day after the EOD candle download.

    earlier the real (paper) SMA445 trades come from the swing engine, which sends
    the normal trade messages. This simulated book is a reference only, written to
    the research data folder and logged -- NOT sent to Telegram (operator:
    Telegram only for actual actions)."""
    from src.market.calendar import is_trading_day

    await asyncio.sleep(90.0)  # past the notifier's 60 s startup quiet window
    while not stop.is_set():
        try:
            today = datetime.now(_IST).date()
            reg = shared.get("strategy_registry")
            if (
                reg is not None
                and reg.get(STRATEGY) is not None
                and is_trading_day(today)
                and shared.get("eod_ohlcv_done_date") == today
                and _sent_date() != today.isoformat()
            ):
                report = await asyncio.to_thread(_run_forward)
                payload = build_payload(report, today)
                STATE.parent.mkdir(parents=True, exist_ok=True)
                STATE.write_text(json.dumps({"sent_date": today.isoformat()}), encoding="utf-8")
                _log.info(
                    "sma445_band_reference_built last_bar=%s open=%d buys=%d sells=%d stale=%s",
                    payload["last_bar"],
                    len(payload["open_positions"]),
                    len(payload["next_open_buys"]),
                    len(payload["next_open_sells"]),
                    payload["stale"],
                )
        except Exception as exc:  # never kill the service; retried after a longer pause
            _log.error("sma445_band_daily_err err=%s: %s", type(exc).__name__, exc)
            await asyncio.sleep(1800.0)
        await asyncio.sleep(300.0)
