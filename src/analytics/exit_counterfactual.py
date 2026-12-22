"""EXIT WHAT-IF RECORDER -- for every early exit, what would the same legs / shares have made had it not fired?

RECORD ONLY. Nothing here places an order, reads a price on a trading path or changes an exit; every hook is wrapped
so a fault here can never touch a trade (operator request: "record this kind of thing for every trade going
forward so that we can analyse it in future").

Unit = one EXIT EVENT: the legs (options) or the shares (equity) closed by one exit, with entry price, exit price, the
price the decision saw (when known), the reason and a small ``context`` (delta, breach streak, minutes since open ...).
``register`` stores it (table ``exit_counterfactuals``, migration 104). ``sample`` -- called from the desk's 5-minute
sweep -- marks the same legs with ONE batched LTP call (non-priority lane, never competing with a stop) about every
5 minutes in the first session and once a day after, until ``horizon_end``; then it fills the verdict:

    delta_vs_exit = (hold_pnl_end - modelled_later_exit_cost) - exit_pnl
    SAVED   delta < -tol   the exit beat holding
    COST    delta >  tol   holding would have beaten the exit
    NEUTRAL otherwise      (tol = max(100, 5% of |exit_pnl|) rupees)

Designed ends (time exit, EOD flatten, expiry) are not recorded: there is nothing to compare them with.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from src.options.paper_slippage import adverse_slippage

_LOG = logging.getLogger("analytics.exit_counterfactual")
_IST = ZoneInfo("Asia/Kolkata")

# Reasons that are the designed end of a trade, not an early exit.
DESIGNED_END_PREFIXES = (
    "SHORT_PREMIUM_TIME",
    "SHORT_PREMIUM_STALE",
    "EXPIRY_DAY_TIME_EXIT",
    "GAMMA_RISK_DTE3",
    "MIS_FORCE_EXIT",
)
FIRST_SESSION_MARK_EVERY = timedelta(minutes=5)
DAILY_MARK_AT = time(15, 25)
INTRADAY_HORIZON_AT = time(15, 20)
SWING_HORIZON_SESSIONS = 5
OPTIONS_HORIZON_SESSIONS = 5
# Cost of a later hold-end exit, charged against the hold side. Options use the paper model (one fill); equity has
# no calibrated figure yet, so a flat 5 bp is used and called out here rather than hidden.
EQUITY_EXIT_COST_FRACTION = 0.0005
MIN_TOLERANCE_RS = 100.0
TOLERANCE_FRACTION = 0.05


@dataclass
class ExitEvent:
    event_id: str
    kind: str  # "OPTIONS" | "EQUITY"
    position_id: str
    strategy: str
    is_paper: bool
    reason: str
    exited_at: datetime
    horizon_end: datetime
    # one dict per closed leg: symbol, side ("BUY"/"SELL" = the ORIGINAL position side), qty, entry_px, exit_px,
    # decision_px (optional: the LTP the exit decision saw)
    legs: list[dict[str, Any]]
    context: dict[str, Any] = field(default_factory=dict)


def is_designed_end(reason: str) -> bool:
    return str(reason or "").upper().startswith(DESIGNED_END_PREFIXES)


def leg_pnl(side: str, qty: float, entry_px: float, px: float) -> float:
    """Rupee P&L of a leg marked at ``px``: a SELL (short) leg gains when price falls."""
    sign = -1.0 if side.upper() in ("SELL", "SHORT") else 1.0
    return sign * (px - entry_px) * qty


def exit_pnl(legs: list[dict[str, Any]]) -> float:
    return sum(leg_pnl(g["side"], g["qty"], g["entry_px"], g["exit_px"]) for g in legs)


def hold_pnl(legs: list[dict[str, Any]], prices: dict[str, float]) -> float | None:
    """P&L of the same legs held to ``prices``; None when any leg has no price (a blind mark is never recorded)."""
    total = 0.0
    for g in legs:
        px = prices.get(g["symbol"])
        if px is None or px <= 0:
            return None
        total += leg_pnl(g["side"], g["qty"], g["entry_px"], px)
    return total


def modelled_exit_cost(kind: str, legs: list[dict[str, Any]], prices: dict[str, float]) -> float:
    """What closing the held legs at hold-end would cost in fill slippage (always >= 0)."""
    if kind == "OPTIONS":
        return float(
            sum(
                adverse_slippage(prices.get(g["symbol"], g["exit_px"]), stop=False) * g["qty"]
                for g in legs
            )
        )
    return float(
        sum(
            prices.get(g["symbol"], g["exit_px"]) * g["qty"] * EQUITY_EXIT_COST_FRACTION
            for g in legs
        )
    )


def verdict_of(delta: float, exit_pnl_value: float) -> str:
    tol = max(MIN_TOLERANCE_RS, TOLERANCE_FRACTION * abs(exit_pnl_value))
    if delta < -tol:
        return "SAVED"
    if delta > tol:
        return "COST"
    return "NEUTRAL"


def finalize(
    kind: str, legs: list[dict[str, Any]], exit_pnl_value: float, series: list[dict[str, Any]]
) -> dict[str, Any]:
    """Verdict fields for a finished horizon; NO_DATA when no mark could be taken."""
    if not series:
        return {"verdict": "NO_DATA"}
    last = series[-1]
    cost = modelled_exit_cost(kind, legs, last.get("px") or {})
    pnls = [float(s["pnl"]) for s in series]
    delta = (float(last["pnl"]) - cost) - exit_pnl_value
    return {
        "hold_pnl_end": round(float(last["pnl"]), 2),
        "hold_best": round(max(pnls), 2),
        "hold_worst": round(min(pnls), 2),
        "delta_vs_exit": round(delta, 2),
        "verdict": verdict_of(delta, exit_pnl_value),
    }


def mark_due(series: list[dict[str, Any]], exited_at: datetime, now: datetime) -> bool:
    """First session: every 5 minutes. Later sessions: once per day from 15:25."""
    if not series:
        return now >= exited_at
    last = datetime.fromisoformat(series[-1]["t"])
    if now.date() == exited_at.date():
        return now - last >= FIRST_SESSION_MARK_EVERY
    return now.date() > last.date() and now.time() >= DAILY_MARK_AT


def _add_sessions(d: date, n: int) -> date:
    from src.market.calendar import is_trading_day  # noqa: PLC0415

    while n > 0:
        d += timedelta(days=1)
        if is_trading_day(d):
            n -= 1
    return d


def horizon_end_for(
    kind: str, *, intraday: bool, exited_at: datetime, expiry: date | None = None
) -> datetime:
    """Intraday: 15:20 the same day. Options desk: expiry (15:25) or 5 sessions, whichever first. Swing: 5 sessions."""
    d = exited_at.date()
    if intraday:
        return datetime.combine(d, INTRADAY_HORIZON_AT, tzinfo=_IST)
    sessions = OPTIONS_HORIZON_SESSIONS if kind == "OPTIONS" else SWING_HORIZON_SESSIONS
    end = _add_sessions(d, sessions)
    if expiry is not None and expiry < end:
        end = max(expiry, d)
    return datetime.combine(end, DAILY_MARK_AT, tzinfo=_IST)


def make_event_id(position_id: str, legs: list[dict[str, Any]], exited_at: datetime) -> str:
    syms = "+".join(sorted(g["symbol"] for g in legs))
    return f"{position_id}|{syms}|{exited_at.strftime('%Y%m%d%H%M%S')}"


# ---------------------------------------------------------------------------------------------- persistence

_POOL: Any = None
_TASKS: set[asyncio.Task[None]] = set()


def configure(pool: Any) -> None:
    """Give the recorder its DB pool (orchestrator boot). Without it every call is a no-op."""
    global _POOL  # noqa: PLW0603
    _POOL = pool


async def _insert(ev: ExitEvent) -> None:
    try:
        await _POOL.execute(
            "INSERT INTO exit_counterfactuals (event_id, kind, position_id, strategy, is_paper, reason, "
            "exited_at, horizon_end, legs, exit_pnl, context) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10,$11::jsonb) ON CONFLICT (event_id) DO NOTHING",
            ev.event_id,
            ev.kind,
            ev.position_id,
            ev.strategy,
            ev.is_paper,
            ev.reason[:500],
            ev.exited_at,
            ev.horizon_end,
            json.dumps(ev.legs),
            round(exit_pnl(ev.legs), 2),
            json.dumps(ev.context, default=str),
        )
    except Exception as exc:  # noqa: BLE001 -- recording must never touch a trade
        _LOG.warning("exit_counterfactual_insert_failed id=%s err=%s", ev.event_id, exc)


def register(ev: ExitEvent) -> None:
    """Record an exit event for tracking. Synchronous and fire-and-forget; never raises."""
    try:
        if _POOL is None or not ev.legs or is_designed_end(ev.reason):
            return
        task = asyncio.get_running_loop().create_task(_insert(ev))
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning(
            "exit_counterfactual_register_failed id=%s err=%s", getattr(ev, "event_id", "?"), exc
        )


async def sample(get_ltp: Any, now: datetime) -> int:
    """Mark every tracked event that is due with ONE batched price call; finalize those past their horizon.

    ``get_ltp`` is the broker's plain (non-priority) ``get_ltp``. Call only while a market is in session. Returns the
    number of rows updated. Never raises.
    """
    if _POOL is None:
        return 0
    try:
        rows = await _POOL.fetch(
            "SELECT event_id, kind, exited_at, horizon_end, legs, exit_pnl, series "
            "FROM exit_counterfactuals WHERE status = 'TRACKING' ORDER BY exited_at LIMIT 200"
        )
        todo = []
        for r in rows:
            series = (
                json.loads(r["series"]) if isinstance(r["series"], str) else list(r["series"] or [])
            )
            past = now >= r["horizon_end"]
            if past or mark_due(series, r["exited_at"].astimezone(_IST), now):
                legs = json.loads(r["legs"]) if isinstance(r["legs"], str) else list(r["legs"])
                todo.append((r, legs, series, past))
        if not todo:
            return 0
        symbols = sorted({g["symbol"] for _, legs, _, _ in todo for g in legs})
        try:
            prices = {k: float(v) for k, v in (await get_ltp(symbols)).items()}
        except Exception as exc:  # noqa: BLE001 -- try again next sweep
            _LOG.warning("exit_counterfactual_price_failed n=%d err=%s", len(symbols), exc)
            prices = {}
        updated = 0
        for r, legs, series, past in todo:
            pnl = hold_pnl(legs, prices)
            if pnl is not None:
                series.append(
                    {
                        "t": now.isoformat(timespec="seconds"),
                        "pnl": round(pnl, 2),
                        "px": {g["symbol"]: prices[g["symbol"]] for g in legs},
                    }
                )
            if past:
                fin = finalize(r["kind"], legs, float(r["exit_pnl"]), series)
                await _POOL.execute(
                    "UPDATE exit_counterfactuals SET series=$2::jsonb, status='DONE', hold_pnl_end=$3, "
                    "hold_best=$4, hold_worst=$5, delta_vs_exit=$6, verdict=$7, finalized_at=now() WHERE event_id=$1",
                    r["event_id"], json.dumps(series), fin.get("hold_pnl_end"), fin.get("hold_best"),
                    fin.get("hold_worst"), fin.get("delta_vs_exit"), fin["verdict"],
                )  # fmt: skip
                _LOG.info(
                    "exit_counterfactual_done id=%s verdict=%s delta=%s",
                    r["event_id"],
                    fin["verdict"],
                    fin.get("delta_vs_exit"),
                )
            elif pnl is not None:
                await _POOL.execute(
                    "UPDATE exit_counterfactuals SET series=$2::jsonb WHERE event_id=$1",
                    r["event_id"],
                    json.dumps(series),
                )
            else:
                continue
            updated += 1
        return updated
    except Exception as exc:  # noqa: BLE001 -- observation only
        _LOG.warning("exit_counterfactual_sample_failed err=%s", exc)
        return 0
