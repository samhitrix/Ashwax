"""Daily trade review: what the book lost to avoidable causes (the design notes).

Read-only, rule-based, no LLM. For one day plus a rolling window, paper and live kept apart:
  * rupees leaked = entry slippage + stop-exit slippage + charges, worst strategy first
  * cost drag (charges as a share of gross profit)
  * rule adherence: stock intraday exits after the square-off window, stock trades with no stop
  * orphans: order intents stuck in SUBMITTED
A check with fewer than 5 samples says "not enough", never a verdict. Writes logs/reviews/<date>.md and <date>.json
(the JSON is read by the scheduled job in src/reporting/trade_review.py).

Usage: python scripts/reports/daily_trade_review.py [--date YYYY-MM-DD] [--days 20]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.reports.stop_slippage_scorecard import slip_pct  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
MIN_SAMPLES = 5
SQUARE_OFF_LATEST = time(15, 25)  # config squares MIS off at 15:10; later than this is a miss
INTRADAY_PRODUCTS = {"MIS", "INTRADAY"}
STUCK_INTENT_HOURS = 24
BAD_PNL_IDS: set[int] = set()  # paper_trades ids with a known wrong P&L, excluded from the review


def entry_slip_rupees(row: dict[str, Any]) -> float | None:
    """Rupees lost between the intended and the filled entry price; positive = worse for us."""
    intended, fill, qty = row.get("intended_price"), row.get("fill_price"), row.get("quantity")
    if not intended or not fill or not qty:
        return None
    signed = (float(fill) - float(intended)) * float(qty)
    side = str(row.get("direction") or "").lower()  # the DB stores "long" / "short"
    if side in ("long", "buy"):
        return signed
    if side in ("short", "sell"):
        return -signed
    return None  # unknown direction: do not guess a sign


def stop_slip_rupees(leg: dict[str, Any]) -> float | None:
    """Rupees lost between a stop trigger and its fill on one closed option leg; positive = worse."""
    pct = slip_pct(leg)
    if pct is None:
        return None
    size = float(leg.get("lots") or 0) * float(leg.get("lot_size") or 0)
    return pct / 100.0 * float(leg["trigger"]) * size


def leak_by_strategy(
    stock: list[dict[str, Any]], options: list[dict[str, Any]]
) -> dict[str, dict[str, float]]:
    """Per strategy: entry slippage, stop-exit slippage and charges in rupees, and their sum."""
    out: dict[str, dict[str, float]] = defaultdict(
        lambda: {"entry": 0.0, "exit": 0.0, "costs": 0.0, "n": 0}
    )
    for r in stock:
        o = out[r["strategy_name"]]
        o["entry"] += entry_slip_rupees(r) or 0.0
        o["costs"] += float(r.get("charges_taxes") or 0.0)
        o["n"] += 1
    for r in options:
        o = out[r["strategy_type"]]
        o["costs"] += float(r.get("charges_taxes") or 0.0)
        o["n"] += 1
        for leg in (r.get("legs") or {}).get("closed", []):
            o["exit"] += stop_slip_rupees(leg) or 0.0
    for o in out.values():
        o["total"] = o["entry"] + o["exit"] + o["costs"]
    return dict(out)


def cost_drag(
    rows: list[dict[str, Any]], pnl_key: str, strategy_key: str
) -> dict[str, dict[str, Any]]:
    """Per strategy: charges as a share of gross profit. Rows without recorded charges are skipped."""
    sums: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0])
    for r in rows:
        if r.get("charges_taxes") is None:
            continue
        s = sums[r[strategy_key]]
        s[0] += float(r[pnl_key] or 0.0) + float(r["charges_taxes"])
        s[1] += float(r["charges_taxes"])
        s[2] += 1
    out: dict[str, dict[str, Any]] = {}
    for name, (gross, costs, n) in sums.items():
        if n < MIN_SAMPLES:
            verdict = "not enough"
        elif gross <= 0:
            verdict = "no gross profit to pay costs from"
        else:
            share = costs / gross
            verdict = f"{share:.0%} of gross" + (" - MORE THAN HALF" if share > 0.5 else "")
        out[name] = {"n": n, "gross": gross, "costs": costs, "verdict": verdict}
    return out


def late_square_off(stock: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stock intraday trades whose exit came after the square-off window."""
    return [
        r
        for r in stock
        if r.get("product") in INTRADAY_PRODUCTS
        and r.get("exit_timestamp")
        and r["exit_timestamp"].astimezone(IST).time() > SQUARE_OFF_LATEST
    ]


def no_stop(stock: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stock trades that never had a protective stop."""
    return [r for r in stock if not r.get("initial_sl") or float(r["initial_sl"]) <= 0]


def stuck_intents(intents: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Order intents still SUBMITTED after STUCK_INTENT_HOURS."""
    limit = now - timedelta(hours=STUCK_INTENT_HOURS)
    return [i for i in intents if i["state"] == "SUBMITTED" and i["created_at"] < limit]


def slip_samples(options: list[dict[str, Any]]) -> dict[str, list[float]]:
    """Stop-exit slippage % per strategy, one value per closed leg that had a trigger."""
    out: dict[str, list[float]] = defaultdict(list)
    for r in options:
        for leg in (r.get("legs") or {}).get("closed", []):
            pct = slip_pct(leg)
            if pct is not None:
                out[r["strategy_type"]].append(pct)
    return out


def exit_verdicts(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per exit reason (first word): how often holding would have beaten the exit, from the what-if recorder
    (src/analytics/exit_counterfactual.py). ``delta`` = hold minus exit in rupees after the later exit cost, so a
    positive total means those exits cost money and a negative one means they paid for themselves."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r.get("verdict") not in ("SAVED", "COST", "NEUTRAL"):
            continue
        key = str(r["reason"]).split()[0]
        o = out.setdefault(key, {"n": 0, "SAVED": 0, "COST": 0, "NEUTRAL": 0, "delta": 0.0})
        o["n"] += 1
        o[r["verdict"]] += 1
        o["delta"] += float(r.get("delta_vs_exit") or 0.0)
    return out


def _money(v: float) -> str:
    return f"Rs {v:,.0f}"


def render_mode(label: str, day: date, days: int, rows: dict[str, Any]) -> list[str]:
    """Markdown for one mode (paper or live)."""
    lines = [f"## {label}"]
    if label == "PAPER":
        lines.append(
            "Paper stop fills use the model's assumed slippage, so stop slippage here shows the model, not the market."
        )
    for title, stock, options in (
        (f"{day}", rows["day_stock"], rows["day_options"]),
        (f"rolling {days} days to {day}", rows["win_stock"], rows["win_options"]),
    ):
        leak = leak_by_strategy(stock, options)
        lines += [f"### Rupees leaked, {title} (positive = lost; entry slip + stop slip + charges)"]
        if not leak:
            lines.append("no closed trades")
        for name, o in sorted(leak.items(), key=lambda kv: (-kv[1]["total"], kv[0])):
            lines.append(
                f"- {name}: {_money(o['total'])} (entry {_money(o['entry'])}, stop {_money(o['exit'])}, "
                f"charges {_money(o['costs'])}) over {int(o['n'])} trades"
            )
    lines.append(f"### Cost drag, rolling {days} days")
    drag = {
        **cost_drag(rows["win_stock"], "pnl_realized", "strategy_name"),
        **cost_drag(rows["win_options"], "realized_pnl", "strategy_type"),
    }
    lines += [f"- {k}: {v['verdict']} (n {v['n']})" for k, v in sorted(drag.items())] or ["none"]
    lines.append(
        f"### Stop-exit slippage %, rolling {days} days (positive = filled worse than trigger)"
    )
    samples = slip_samples(rows["win_options"])
    for name, vals in sorted(samples.items()):
        if len(vals) < MIN_SAMPLES:
            lines.append(f"- {name}: not enough (n {len(vals)})")
        else:
            lines.append(f"- {name}: median {statistics.median(vals):.2f}% (n {len(vals)})")
    if not samples:
        lines.append("none")
    lines.append(
        f"### Exit verdicts, rolling {days} days (would holding have beaten the exit? delta > 0 = the exits cost money)"
    )
    verdicts = exit_verdicts(rows.get("win_exits", []))
    for name, o in sorted(verdicts.items(), key=lambda kv: (-kv[1]["delta"], kv[0])):
        if o["n"] < MIN_SAMPLES:
            lines.append(f"- {name}: not enough (n {o['n']}, saved {o['SAVED']}, cost {o['COST']})")
        else:
            lines.append(
                f"- {name}: exit saved {o['SAVED']}, cost {o['COST']}, neutral {o['NEUTRAL']} "
                f"(n {o['n']}); holding would have made {_money(o['delta'])} more"
            )
    if not verdicts:
        lines.append("none finished yet")
    late, bare = late_square_off(rows["win_stock"]), no_stop(rows["win_stock"])
    lines += [
        f"### Rule adherence, rolling {days} days",
        f"- stock intraday exits after {SQUARE_OFF_LATEST:%H:%M}: {len(late)}"
        + "".join(
            f"\n  - trade {r['id']} {r['strategy_name']} exit {r['exit_timestamp'].astimezone(IST):%m-%d %H:%M}"
            for r in late
        ),
        f"- stock trades with no stop: {len(bare)}"
        + "".join(f"\n  - trade {r['id']} {r['strategy_name']}" for r in bare),
    ]
    return lines


def summarise_mode(rows: dict[str, Any]) -> dict[str, Any]:
    """Headline numbers for one mode, for the Telegram message and the Alerts tab."""
    day = leak_by_strategy(rows["day_stock"], rows["day_options"])
    win = leak_by_strategy(rows["win_stock"], rows["win_options"])
    drag = {
        **cost_drag(rows["win_stock"], "pnl_realized", "strategy_name"),
        **cost_drag(rows["win_options"], "realized_pnl", "strategy_type"),
    }
    worst = sorted(win.items(), key=lambda kv: (-kv[1]["total"], kv[0]))[:3]
    return {
        "day_total": round(sum(o["total"] for o in day.values()), 2),
        "day_trades": int(sum(o["n"] for o in day.values())),
        "window_total": round(sum(o["total"] for o in win.values()), 2),
        "top": [[name, round(o["total"], 2)] for name, o in worst],
        "cost_flags": sorted(
            k
            for k, v in drag.items()
            if "MORE THAN HALF" in v["verdict"] or "no gross" in v["verdict"]
        ),
        "late_exits": len(late_square_off(rows["win_stock"])),
        "no_stop": len(no_stop(rows["win_stock"])),
    }


def load(
    cur: Any, is_paper: bool, since: datetime
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Closed stock trades and closed options positions since ``since``."""
    table = "paper_trades" if is_paper else "trades"
    dup = "AND exit_reason IS DISTINCT FROM 'manual_dup_entry_cleanup'" if is_paper else ""
    cur.execute(
        f"""SELECT id, strategy_name, direction, COALESCE(original_quantity, quantity) AS quantity,
                   intended_price, fill_price, initial_sl, product, pnl_realized, charges_taxes,
                   exit_timestamp
              FROM {table}
             WHERE order_state = 'CLOSED' AND exit_timestamp >= %s {dup}""",  # noqa: S608 -- constants only
        (since,),
    )
    cols = [c[0] for c in cur.description]
    stock = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    stock = [r for r in stock if not (is_paper and r["id"] in BAD_PNL_IDS)]
    cur.execute(
        """SELECT position_id, strategy_type, realized_pnl, charges_taxes, closed_at, legs
             FROM options_positions
            WHERE status = 'CLOSED' AND is_paper = %s AND closed_at >= %s""",
        (is_paper, since),
    )
    cols = [c[0] for c in cur.description]
    options = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    for r in options:
        if isinstance(r["legs"], str):
            r["legs"] = json.loads(r["legs"])
    return stock, options


def load_exits(cur: Any, conn: Any, is_paper: bool, since: datetime) -> list[dict[str, Any]]:
    """Finished what-if rows since ``since``; [] while migration 104 is not applied."""
    try:
        cur.execute(
            """SELECT reason, verdict, delta_vs_exit, exited_at FROM exit_counterfactuals
                WHERE status = 'DONE' AND is_paper = %s AND exited_at >= %s""",
            (is_paper, since),
        )
    except Exception:  # noqa: BLE001 -- table missing: the review must still run
        conn.rollback()
        return []
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def on_day(rows: list[dict[str, Any]], key: str, day: date) -> list[dict[str, Any]]:
    """Rows whose ``key`` timestamp falls on ``day`` in IST."""
    return [r for r in rows if r[key] and r[key].astimezone(IST).date() == day]


def main() -> int:
    import psycopg2
    from dotenv import dotenv_values

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", default=None, help="IST date to review, default today")
    ap.add_argument("--days", type=int, default=20)
    args = ap.parse_args()
    day = date.fromisoformat(args.date) if args.date else datetime.now(IST).date()
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=IST)
    since = datetime.combine(day - timedelta(days=args.days - 1), time.min, tzinfo=IST)

    out = [
        f"# Trade review {day}",
        "Read-only, rule-based. Rupees leaked: positive = lost to avoidable causes.",
    ]
    modes: dict[str, Any] = {}
    conn = psycopg2.connect(dotenv_values(ROOT / ".env")["DB_URL"])
    with conn, conn.cursor() as cur:
        for label, is_paper in (("PAPER", True), ("LIVE", False)):
            stock, options = load(cur, is_paper, since)
            stock = [r for r in stock if r["exit_timestamp"] < end]
            options = [r for r in options if r["closed_at"] < end]
            mode_rows = {
                "day_stock": on_day(stock, "exit_timestamp", day),
                "day_options": on_day(options, "closed_at", day),
                "win_stock": stock,
                "win_options": options,
                "win_exits": [
                    r for r in load_exits(cur, conn, is_paper, since) if r["exited_at"] < end
                ],
            }
            out += render_mode(label, day, args.days, mode_rows)
            modes[label.lower()] = summarise_mode(mode_rows)
        cur.execute("SELECT state, created_at FROM order_intents")
        intents = [{"state": s, "created_at": c} for s, c in cur.fetchall()]
    stuck = stuck_intents(intents, datetime.now(IST))
    out += [
        "## Orphans",
        f"- order intents stuck in SUBMITTED over {STUCK_INTENT_HOURS}h: {len(stuck)}",
    ]

    target = ROOT / "logs" / "reviews" / f"{day}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(out) + "\n", encoding="utf-8")
    summary = {
        "date": str(day),
        "days": args.days,
        "modes": modes,
        "stuck_intents": len(stuck),
        "report": str(target),
    }
    target.with_suffix(".json").write_text(
        json.dumps(summary, indent=1, sort_keys=True), encoding="utf-8"
    )
    print("\n".join(out))
    print(f"\nwritten {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
