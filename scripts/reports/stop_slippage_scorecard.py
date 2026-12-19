"""Stop-exit slippage scorecard (the design notes, goal G1).

Every closed short leg that had a stop trigger, LIVE positions only by default: slippage % = how far the
fill landed beyond the trigger (a short leg is bought back, so above the trigger is worse). Split by
``exit_method`` ("engine" = today's poll + market order, "exchange" = the resting exchange stop) so the
two can be compared week by week. Read-only.

Usage: python scripts/reports/stop_slippage_scorecard.py [--days 7] [--paper]
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

import psycopg2
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]


def slip_pct(leg: dict[str, Any]) -> float | None:
    """% beyond the trigger, positive = worse; None when the leg had no stop trigger."""
    trigger, fill = leg.get("trigger"), leg.get("exit_premium")
    if not trigger or fill is None:
        return None
    signed = float(fill) - float(trigger)
    if leg.get("direction") == "BUY":
        signed = -signed
    return signed / float(trigger) * 100.0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--paper", action="store_true", help="paper positions instead of live")
    args = ap.parse_args()
    conn = psycopg2.connect(dotenv_values(ROOT / ".env")["DB_URL"])
    with conn, conn.cursor() as cur:
        cur.execute(
            "SELECT strategy_type, COALESCE(exec_broker, broker, '-'), legs FROM options_positions "
            "WHERE is_paper = %s AND opened_at >= now() - make_interval(days => %s)",
            (args.paper, args.days),
        )
        rows = cur.fetchall()
    groups: dict[tuple[str, str, str], list[float]] = defaultdict(list)
    for strategy, broker, legs in rows:
        legs = json.loads(legs) if isinstance(legs, str) else (legs or {})
        for leg in legs.get("closed", []):
            pct = slip_pct(leg)
            if pct is not None:
                groups[(strategy, broker, leg.get("exit_method") or "engine")].append(pct)
    mode = "PAPER" if args.paper else "LIVE"
    print(f"Stop slippage, {mode}, last {args.days} days (positive % = filled worse than trigger)")
    if not groups:
        print("no stop exits in range")
        return 0
    print(f"{'strategy':40} {'broker':10} {'method':9} {'n':>4} {'median%':>8} {'p90%':>7}")
    for (strategy, broker, method), vals in sorted(groups.items()):
        vals.sort()
        p90 = vals[min(len(vals) - 1, int(0.9 * len(vals)))]
        print(
            f"{strategy:40} {broker:10} {method:9} {len(vals):>4} "
            f"{statistics.median(vals):>8.2f} {p90:>7.2f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
