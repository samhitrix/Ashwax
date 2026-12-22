"""Seller-desk orchestration — the full decision + execution pipeline.

Connects every module built this session into one flow:

  chain_fetcher/volatility_engine (already looped, foundation sub-project)
    -> regime_classifier + event_calendar
    -> strategy_selector.candidates() (regime+IVR gate)
    -> structure_builder (real legs per candidate, from strike_selector)
    -> real EV computed from actual leg premiums (spec §4's own EV formula:
       AverageWin/AverageLoss tied directly to position_manager's own
       profit-target/stop-loss percentages — not invented separately)
    -> rom_tracker + position_sizer (margin + Greeks budget gates)
    -> options_leg_executor (protection-first placement)
    -> in-memory position tracking for the monitoring loops, mirrored to
       options_positions (migration 051) when a repo is injected

Position state lives primarily in memory (self.positions); when a repo is
injected (see __init__), every open/close is best-effort persisted to
options_positions so restore_positions() can rebuild self.positions after a
process restart — see run_cycle's insert_position call and
_close_position's close_position call. Persistence never blocks a live
trade: a DB failure here is logged and swallowed, not raised. Entry-time
Greeks are NOT round-tripped precisely (no per-position live Greeks
tracking). Realized PnL at close (options_positions.realized_pnl, added
earlier) is computed from each leg's LTP captured immediately before its
market close order is placed (options_leg_executor.close_leg) -- an
APPROXIMATION of the real fill price, not a confirmed one (no fill-polling
exists for this close path, unlike the equity OrderMonitor). If any leg's
LTP fetch fails, realized_pnl is stored as NULL (incomplete) rather than a
partially-wrong number.

Margin is estimated via the standard defined-risk-spread convention
(width x lot_size - credit received) — not a real SPAN margin call, since
this build has no verified pre-trade margin API. Documented approximation,
not fabricated precision.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

from asyncpg.exceptions import UniqueViolationError

from src.analytics import exit_counterfactual as _whatif
from src.infrastructure import alert_display
from src.notifications import EventKind, notify
from src.notifications.events import Segment
from src.options import desk_book_levels as _desk_levels
from src.options import exchange_stop as _xstop
from src.options import giveback_shadow as _giveback
from src.options import options_kill_switch as _kill_switch
from src.options import seller_settings as _seller_settings
from src.options.adjustment_engine import estimate_adjustment_cost, evaluate_adjustment
from src.options.ev_calibration_gate import calibrated_ev_inputs, ev_calibration_mode
from src.options.expiry_guardian import evaluate as guardian_evaluate
from src.options.expiry_selector import dte as compute_dte
from src.options.expiry_selector import pre_entry_dte_check_from_expiry, select_calendar_expiries
from src.options.gap_risk_monitor import blocking_check as gap_blocking_check
from src.options.gap_risk_monitor import run_gap_stress_test
from src.options.greeks import DEFAULT_RISK_FREE_RATE, days_to_years
from src.options.greeks import greeks as bs_greeks
from src.options.greeks_budget import GreeksBudget, PortfolioGreeks, to_rupees
from src.options.greeks_monitor import (
    LegGreekInputs,
    PortfolioGreeksRs,
    check_delta_budget,
    check_gamma_budget,
    check_vega_budget,
    pnl_attribution_native,
)
from src.options.margin_monitor import evaluate_position_margin, new_entries_blocked
from src.options.options_autopsy import run_autopsy
from src.options.paper_slippage import adverse_slippage, paper_close_price
from src.options.portfolio_loss_monitor import circuit_breaker_check
from src.options.position_manager import (
    ManagementAction,
    check_delta_breach_any_leg,
    single_sided_tested_delta,
)
from src.options.position_manager import evaluate_position as pm_evaluate_position
from src.options.position_sizer import size_position
from src.options.rom_tracker import rom_gate
from src.options.seller_crm_adapter import build_seller_crm_signal
from src.options.short_premium import (
    DESIGNED_LOSS_CAP_BUFFER,
    SHORT_PREMIUM_TYPES,
    is_strangle_position,
)
from src.options.trend_call_buyer import BUYER_TYPE
from src.options.strategy_selector import (
    StrategySelector,
    calibrated_pop,
    compute_ev,
    debit_vertical_pop,
    estimate_pop,
    sizing_multiplier,
)
from src.options.strike_selector import find_strike_by_delta, row_is_liquid
from src.options.structure_builder import (
    build_structure,
    build_two_expiry_structure,
    leg_from_chain_row,
)
from src.options.structure_builder import short_delta as target_short_delta
from src.options.structure_selector import OptionLeg
from src.options.trend_call_buyer import BUYER_TYPE
from src.risk.crm import CentralRiskManager, CRMContext, registry_name_of
from src.risk.gate_log import log_gate_decisions

if TYPE_CHECKING:
    from src.db.repositories.options import OptionsRepository
    from src.options.chain_fetcher import ChainFetcher
    from src.options.event_calendar import EventCalendar
    from src.options.nfo_chain import OptionChain
    from src.options.options_leg_executor import OptionsLegExecutor

_LOG = logging.getLogger("options.seller_desk")

# Why-no-trade capture: every refusal inside one run_cycle is already logged with one of
# these markers; a handler collects them for the cycle in progress, so the reason reaches the DB / Options
# tab without touching each of the ~15 refusal sites.
_REFUSAL_MARKERS = (
    "no_trade_reason",
    "entries_blocked",
    "already_open",
    "pre_entry_blocked",
    "selling_blocked",
    "no_executor_for_mode",
    "crm_unavailable",
    "seller_desk_crm_",
    "seller_desk_execution",
    "seller_desk_margin_",
    "g9_no_verdict",
)
_CYCLE_REASONS: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "seller_desk_cycle_reasons", default=None
)


class _RefusalCapture(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        sink = _CYCLE_REASONS.get()
        if sink is None or record.levelno < logging.INFO:
            return
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 -- capture must never break logging
            return
        if any(m in msg for m in _REFUSAL_MARKERS):
            sink.append(msg)


_LOG.addHandler(_RefusalCapture())
NO_TRADE_ALERT_MINUTES = 60
_OUT_OF_BAND = re.compile(
    r"reason=expiry_out_of_band .*nearest_expiry_dte=(-?\d+) band=\((\d+),(\d+)\)"
)


def expiry_window_wait(reasons: list[str], today: date) -> str | None:
    """A cycle whose ONLY refusals are expiry_out_of_band is a scheduled wait, not a refusal.

    BANKNIFTY has monthly expiries only, so in low-IV mode (10-18 DTE band) it has no expiry in the band for
    most of the month (operator: "refused 69x" every day read like a fault). Returns a plain
    "waiting: ... opens ~<date>" line, or None when any other refusal is present.
    """
    found = [m for m in (_OUT_OF_BAND.search(r) for r in reasons) if m is not None]
    if not reasons or len(found) != len(reasons):
        return None
    opens: list[tuple[date, int, int, int]] = []
    for m in found:
        dte_now, lo, hi = int(m.group(1)), int(m.group(2)), int(m.group(3))
        day = today + timedelta(days=max(dte_now - hi, 0))
        while day.weekday() >= 5:
            day += timedelta(days=1)
        opens.append((day, dte_now, lo, hi))
    day, dte_now, lo, hi = min(opens)
    return (
        f"waiting: no expiry in the {lo}-{hi} day window (nearest is {dte_now} days away), "
        f"opens ~{day:%d %b}"
    )


# Directional side of each vertical. Every index in the universe (NIFTY/BANKNIFTY) moves
# together (~0.9), so two same-side spreads are one bet counted twice.
_DIRECTIONAL_SIDE = {
    "bull_put_spread": "bull",
    "bull_call_spread": "bull",
    "bear_call_spread": "bear",
    "bear_put_spread": "bear",
}

# Credit verticals whose width is fitted to the per-lot risk budget (see evaluate_and_size).
_WIDTH_CAPPED_TYPES = frozenset({"bull_put_spread", "bear_call_spread"})
_IST = ZoneInfo("Asia/Kolkata")
# A failed operator close (config operator_actions.close_position_ids) is retried at most this
# often per id: a transient broker error (timeout, rate limit) clears within minutes, a
# persistent one needs the operator, who was alerted by the CRITICAL log on the first failure.
_OPERATOR_CLOSE_RETRY_SECONDS = 300
_monotonic = time.monotonic  # module seam so tests can drive the retry clock
# A live leg the broker shows flat is booked as closed outside the agent only when a second read
# at least this long after the first still shows it flat: one tick of the fastest options loop
# (short_premium, 10 s), so the confirming read is always a separate cycle's, never the same one.
_FLAT_CONFIRM_S = 10.0


def _net_key(tradingsymbol: str) -> str:
    """The broker net-book key ("EXCH:SYMBOL") of a leg's tradingsymbol."""
    return tradingsymbol if ":" in tradingsymbol else f"NFO:{tradingsymbol}"


def _signed_qty(leg: OptionLeg) -> int:
    """A leg's quantity signed as the broker book holds it (+ long, - short)."""
    return leg.quantity if leg.direction == "BUY" else -leg.quantity


def _exit_lots(held: int, others: int, leg: OptionLeg) -> int | None:
    """Lots an exit of ``leg`` must send: the broker's quantity ``held`` (its instrument and product)
    less what our other legs account for. None = not safe to tell: broker flat or the opposite way,
    not whole lots, or short of the record while another of our legs shares the instrument."""
    signed = _signed_qty(leg)
    mine = held - others
    if mine * signed <= 0 or abs(mine) % leg.lot_size or (abs(mine) < abs(signed) and others):
        return None
    return abs(mine) // leg.lot_size


async def _last_price(executor: Any, tradingsymbol: str) -> float | None:
    """Best-effort LTP for booking an exit estimate; None when it cannot be read."""
    fn = getattr(executor, "last_price", None)
    if fn is None:
        return None
    try:
        return cast("float | None", await fn(tradingsymbol))
    except Exception as exc:  # noqa: BLE001 -- an estimate only; the fill sweep corrects it
        _LOG.warning("seller_desk_ltp_unread symbol=%s err=%r", tradingsymbol, exc)
        return None


# Hypothesis F2 (config options_settings.json options_expiry_day).
EXPIRY_DAY_TYPE = "options_expiry_day"
_SINGLE_SIDED_TYPES = frozenset({"bull_put_spread", "bear_call_spread"})
# Hosted strategies that hold their own slot: the DB duplicate-reconciler must never
# delete their rows (a 4th NIFTY row would otherwise be hard-deleted as a "duplicate").
# The paper trend call buyer (src/options/trend_call_buyer.py) is intraday and holds its own slot too.
HOSTED_STRATEGY_TYPES: frozenset[str] = frozenset(
    {EXPIRY_DAY_TYPE, *SHORT_PREMIUM_TYPES, BUYER_TYPE}
)
# Hypothesis AA (config options_settings.json nifty_weekly_iron_condor): positional weekly iron condor held
# overnight to the NEXT weekly expiry. Its own slot like the hosted strategies above (outside the desk's
# shared-risk ceiling), but a CARRY position (NOT in HOSTED_STRATEGY_TYPES), so the gap stress sees it.
WEEKLY_CONDOR_TYPE = "nifty_weekly_iron_condor"
# Desk-hosted strategies that carry their OWN paper/live mode (registry execution_mode).
HOSTED_OWN_MODE_TYPES = frozenset(
    {EXPIRY_DAY_TYPE, *SHORT_PREMIUM_TYPES, WEEKLY_CONDOR_TYPE, BUYER_TYPE}
)
# Strategies with their own slot: never a desk "duplicate", never counted in the desk's own slots.
OWN_SLOT_TYPES = frozenset({*HOSTED_STRATEGY_TYPES, WEEKLY_CONDOR_TYPE})


def is_same_day_position(pos: OpenPosition) -> bool:
    """True for a position that is flat by today's close (intraday engine strategies, the expiry-day
    structure, or every leg on the INTRADAY/MIS product). Its risk is held by its stops and the daily-loss
    caps; the overnight controls (Greeks budget, gap stress) measure CARRY positions only
    (the design notes)."""
    if pos.strategy_type in HOSTED_STRATEGY_TYPES:
        return True
    legs = [*pos.income_legs, *pos.protection_legs]
    return bool(legs) and all(
        str(getattr(lg, "product", "")).upper() in ("INTRADAY", "MIS") for lg in legs
    )


# The desk's OWN structures (bull_put_spread, iron_condor, ...) all trade under this one
# registry entry -- matches seller_crm_adapter.build_seller_crm_signal's own default.
DESK_OWN_STRATEGY_NAME = "options_seller_desk_v3"

# Operator rule earlier: every options strategy trades >= 2 lots -- one lot never covers the fixed
# per-order costs live. A risk-sized structure that fits fewer lots is SKIPPED, never sized up past its
# risk budget. (The short-premium strategies set their fixed lots in config, already >= 2.)
MIN_LOTS = 2


def _registry_strategy_for(structure_type: str) -> str:
    """Map an OpenPosition.strategy_type (a STRUCTURE, e.g. "bull_put_spread",
    "iron_condor") to its REGISTRY strategy name -- the unit config/capital.json's
    per-strategy daily-loss kill operates on. Every desk-own structure type shares one
    registry entry; the hosted strategies (B, F) are already registry-named 1:1."""
    return structure_type if structure_type in HOSTED_OWN_MODE_TYPES else DESK_OWN_STRATEGY_NAME


def _alert_strategy_name(structure_type: str) -> str:
    """Strategy shown at the top of an options Telegram alert: the registry name, plus the
    structure when the desk hosts several under one name ("options_seller_desk_v3 · iron_condor")."""
    registry = _registry_strategy_for(structure_type)
    return registry if registry == structure_type else f"{registry} · {structure_type}"


def _alert_leg_name(underlying: str, expiry: date, strike: float, instrument_type: str) -> str:
    """Full contract name for alerts, same as the dashboard: "SENSEX 03DEC 83900 PE"."""
    return f"{underlying.split(':')[-1]} {expiry.strftime('%d%b').upper()} {strike:g} {instrument_type}"


_VERTICAL_OR_WINGED = frozenset(
    {
        "bull_put_spread",
        "bear_call_spread",
        "bull_call_spread",
        "bear_put_spread",
    }
)
# Four-leg wing structures: price can breach only ONE side at expiry, so max loss is
# the wider SIDE's own width, not the full span from the put wing to the call wing
# (earlier fix -- see _max_side_width).
_FOUR_LEG_WINGED = frozenset({"iron_condor", "iron_butterfly"})


@dataclass
class OpenPosition:
    position_id: str
    underlying: str
    strategy_type: str
    direction: str  # "credit" | "debit"
    protection_legs: list[OptionLeg]
    income_legs: list[OptionLeg]
    entry_premium: float
    entry_margin: float
    expiry: date
    entered_at: datetime
    adjustments_made: int = 0
    # Per-lot entry-time Greeks (see _per_lot_greeks). Stale by design -- not
    # refreshed after entry -- but real, unlike the zeros portfolio_greeks()
    # used to sum. Zero for rows whose entry_* columns were never populated.
    entry_greeks: PortfolioGreeks = field(default_factory=PortfolioGreeks)
    # Entry-time context for the post-close autopsy (migration 071); None on rows
    # opened before it existed -- the autopsy then skips the questions needing it.
    entry_regime: str | None = None
    entry_atm_iv: float | None = None
    entry_spot: float | None = None
    entry_short_delta: float | None = None
    was_breached: bool = False
    # High-water mark of unrealized P&L (rupees), persisted (migration 082) so a restart
    # does not forget it. Feeds position_manager.check_breakeven_lock (debit structures).
    peak_unrealized_pnl: float | None = None
    # Own paper/live mode, fixed for the position's life (desk entries and restore always set
    # it explicitly, so flipping the desk's mode never reinterprets an open position).
    # None = the desk's mode (legacy callers/tests only).
    is_paper: bool | None = None
    # options_intraday_short_premium only: legs already closed one at a time (per-leg SL), as the persisted
    # dicts (premium, exit_premium, lots, lot_size, direction ...), and the rules frozen at
    # entry (SL % per leg, exit time, LLM shadow verdict). Both ride in options_positions.legs.
    closed_legs: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    # Live broker whose executor placed it (options_positions.exec_broker); None for paper
    # (and for a live row restored before migration 089 = "kite"). Exits use ONLY this broker.
    exec_broker: str | None = None
    # Restored live position whose broker has no executor this process (never rerouted). Still
    # fully managed: every exit is evaluated and a CRITICAL alert fires when one cannot be sent.
    broker_unwired: bool = False
    # ON HOLD (see SellerDesk.held_positions): why. None = managed. Only states where no order
    # can safely be sent: "partial_close" (resolved automatically each sweep, see
    # _resolve_held_positions) | "expired_live_row" (contract already settled by the exchange).
    hold_reason: str | None = None
    # Defined max loss in rupees (options_positions.max_loss): what the shared-risk ceiling counts.
    max_loss: float = 0.0

    @property
    def hold(self) -> bool:
        return self.hold_reason is not None

    @property
    def lots(self) -> int:
        legs = self.income_legs or self.protection_legs
        if not legs and self.closed_legs:
            return max(int(c.get("lots", 1)) for c in self.closed_legs) or 1
        return max((leg.lots for leg in legs), default=1) or 1

    @property
    def closed_pnl(self) -> float:
        """Realized rupees of the legs already closed (a short leg gains as price falls)."""
        total = 0.0
        for c in self.closed_legs:
            qty = int(c.get("lots", 1)) * int(c.get("lot_size", 1))
            sign = 1.0 if c.get("direction") == "BUY" else -1.0
            total += sign * (float(c["exit_premium"]) - float(c["premium"])) * qty
        return total


def _net_premium(protection_legs: list[OptionLeg], income_legs: list[OptionLeg]) -> float:
    total = 0.0
    for leg in protection_legs + income_legs:
        sign = -1.0 if leg.direction == "BUY" else 1.0
        total += sign * leg.premium * leg.quantity
    return total


def _structure_width(protection_legs: list[OptionLeg], income_legs: list[OptionLeg]) -> float:
    strikes = [leg.strike for leg in protection_legs + income_legs]
    return (max(strikes) - min(strikes)) if strikes else 0.0


def _max_side_width(protection_legs: list[OptionLeg], income_legs: list[OptionLeg]) -> float:
    """TRUE max-loss width for a 4-leg wing structure (iron condor / iron butterfly):
    the underlying can only finish beyond ONE side's strikes at expiry, so max loss is
    the WIDER of the two sides' own width, never the full span from the put wing to
    the call wing. Using the full span (the old _structure_width, still correct for a
    2-leg vertical) overstated max loss by roughly 2x for a symmetric structure -- it
    fed lot sizing, the ROM gate, paper margin commitment, and the persisted max_loss
    figure, all too conservative."""
    legs = protection_legs + income_legs
    calls = [leg.strike for leg in legs if leg.instrument_type == "CE"]
    puts = [leg.strike for leg in legs if leg.instrument_type == "PE"]
    call_width = (max(calls) - min(calls)) if len(calls) >= 2 else 0.0
    put_width = (max(puts) - min(puts)) if len(puts) >= 2 else 0.0
    return max(call_width, put_width)


def estimate_economics(
    strategy_type: str,
    protection_legs: list[OptionLeg],
    income_legs: list[OptionLeg],
    lot_size: int,
    lots: int,
) -> tuple[float, float, float, str]:
    """(max_loss, max_profit, net_premium, direction) from REAL leg premiums.

    width x lot_size - credit is the standard defined-risk vertical/IC/IB
    max-loss convention. Straddle/strangle max_profit is theoretically
    unbounded — bounded here at 1.5x debit paid as a documented EV-input
    simplification (no expected-move distribution model in this build).
    """
    net_premium = _net_premium(protection_legs, income_legs)
    direction = "credit" if net_premium > 0 else "debit"

    if strategy_type in _VERTICAL_OR_WINGED or strategy_type in _FOUR_LEG_WINGED:
        width = (
            _max_side_width(protection_legs, income_legs)
            if strategy_type in _FOUR_LEG_WINGED
            else _structure_width(protection_legs, income_legs)
        )
        notional_width = width * lot_size * lots
        if direction == "credit":
            return max(notional_width - net_premium, 0.0), net_premium, net_premium, direction
        debit = -net_premium
        return debit, max(notional_width - debit, 0.0), net_premium, direction

    debit = -net_premium
    return debit, debit * 1.5, net_premium, "debit"


def build_expiry_butterfly(
    chain: OptionChain, lots: int, *, wing_points: float
) -> tuple[list[OptionLeg], list[OptionLeg]] | None:
    """Hypothesis F2: short ATM CE + PE (strike nearest spot), long wings exactly
    ``wing_points`` away. All four legs must be liquid; never a substituted strike."""
    rows = [r for r in chain.strikes if r.call is not None and r.put is not None]
    if not rows:
        return None
    atm = min(rows, key=lambda r: abs(r.strike - chain.spot))
    by_strike = {r.strike: r for r in chain.strikes}
    up, dn = by_strike.get(atm.strike + wing_points), by_strike.get(atm.strike - wing_points)
    if up is None or dn is None:
        return None
    if not (
        row_is_liquid(atm, "CE")
        and row_is_liquid(atm, "PE")
        and row_is_liquid(up, "CE")
        and row_is_liquid(dn, "PE")
    ):
        return None
    legs = [
        leg_from_chain_row(dn, "PE", "BUY", lots, chain.lot_size),
        leg_from_chain_row(up, "CE", "BUY", lots, chain.lot_size),
        leg_from_chain_row(atm, "PE", "SELL", lots, chain.lot_size),
        leg_from_chain_row(atm, "CE", "SELL", lots, chain.lot_size),
    ]
    if any(leg is None for leg in legs):
        return None
    full = cast("list[OptionLeg]", legs)
    return full[:2], full[2:]


def build_pct_condor(
    chain: OptionChain, lots: int, *, distance_pct: float, wing_points: float
) -> tuple[list[OptionLeg], list[OptionLeg]] | None:
    """Hypothesis AA: short CE / PE at the strikes nearest spot x (1 +/- distance_pct/100), long wings exactly
    ``wing_points`` beyond each short. Both shorts must be out of the money and all four legs liquid; never a
    substituted strike."""
    calls = [r for r in chain.strikes if r.call is not None]
    puts = [r for r in chain.strikes if r.put is not None]
    if not calls or not puts:
        return None
    sc = min(calls, key=lambda r: abs(r.strike - chain.spot * (1 + distance_pct / 100.0)))
    sp = min(puts, key=lambda r: abs(r.strike - chain.spot * (1 - distance_pct / 100.0)))
    if sc.strike <= chain.spot or sp.strike >= chain.spot:
        return None
    by_strike = {r.strike: r for r in chain.strikes}
    wc, wp = by_strike.get(sc.strike + wing_points), by_strike.get(sp.strike - wing_points)
    if wc is None or wp is None:
        return None
    if not (
        row_is_liquid(sc, "CE")
        and row_is_liquid(sp, "PE")
        and row_is_liquid(wc, "CE")
        and row_is_liquid(wp, "PE")
    ):
        return None
    legs = [
        leg_from_chain_row(wp, "PE", "BUY", lots, chain.lot_size),
        leg_from_chain_row(wc, "CE", "BUY", lots, chain.lot_size),
        leg_from_chain_row(sp, "PE", "SELL", lots, chain.lot_size),
        leg_from_chain_row(sc, "CE", "SELL", lots, chain.lot_size),
    ]
    if any(leg is None for leg in legs):
        return None
    full = cast("list[OptionLeg]", legs)
    return full[:2], full[2:]


def _apply_paper_entry_slippage(legs: list[OptionLeg]) -> None:
    """Paper entry fills booked like a live market order: a SELL gets paper_slippage less, a BUY pays it
    more (no real fill exists in paper to correct the price later)."""
    for leg in legs:
        slip = adverse_slippage(leg.premium, stop=False)
        if leg.direction == "SELL":
            leg.premium = max(leg.premium - slip, 0.05)
        else:
            leg.premium = leg.premium + slip


def model_credit_points(
    protection_legs: list[OptionLeg],
    income_legs: list[OptionLeg],
    spot: float,
    vix: float | None,
    now: datetime,
) -> float | None:
    """The research model's credit for these strikes (Black-Scholes, India VIX as flat IV,
    time to 15:30 in trading days) -- logged beside the REAL credit so the model's key
    assumption is checked on every live/paper entry (the design notes)."""
    if not vix or vix <= 0:
        return None
    from src.options.greeks import bs_price  # noqa: PLC0415

    mins = max((15 * 60 + 30) - (now.hour * 60 + now.minute), 1)
    t = mins / 375.0 / 252.0
    total = 0.0
    for leg in protection_legs + income_legs:
        p = bs_price(spot, leg.strike, t, DEFAULT_RISK_FREE_RATE, vix / 100.0, leg.instrument_type)
        total += p if leg.direction == "SELL" else -p
    return total


def _per_lot_greeks(
    chain: OptionChain,
    protection_legs: list[OptionLeg],
    income_legs: list[OptionLeg],
    lots: int,
    *,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
) -> PortfolioGreeks:
    """Real gamma/theta/vega per lot, recomputed from the chain's stored IV
    per strike (Black-Scholes, same solver the rest of this build uses) —
    not left as an unimplemented zero."""
    t = days_to_years(chain.days_to_expiry)
    by_strike = {row.strike: row for row in chain.strikes}
    delta = gamma = theta = vega = 0.0
    if lots <= 0 or t <= 0.0:
        return PortfolioGreeks()
    for leg in protection_legs + income_legs:
        row = by_strike.get(leg.strike)
        if row is None:
            continue
        iv = row.call_iv if leg.instrument_type == "CE" else row.put_iv
        if iv is None:
            continue
        g = bs_greeks(chain.spot, leg.strike, t, risk_free_rate, iv, leg.instrument_type)
        sign = 1.0 if leg.direction == "BUY" else -1.0
        delta += sign * g["delta"] * leg.lot_size
        gamma += sign * g["gamma"] * leg.lot_size
        theta += sign * g["theta"] * leg.lot_size
        vega += sign * g["vega"] * leg.lot_size
    return PortfolioGreeks(
        net_delta=delta / lots, net_gamma=gamma / lots, net_theta=theta / lots, net_vega=vega / lots
    )


async def evaluate_and_size(
    *,
    strategy_type: str,
    chain: OptionChain,
    options_capital: float,
    risk_per_trade_pct: float,
    margin_safety_pct: float,
    available_margin: float,
    current_greeks: PortfolioGreeks,
    greeks_budget: GreeksBudget,
    dte_value: int,
    min_rom_pct: float,
    executor: OptionsLegExecutor,
    ivr: float | None = None,
    full_risk_per_trade_pct: float | None = None,
    min_lots: int | None = None,
    notes: list[str] | None = None,
) -> tuple[list[OptionLeg], list[OptionLeg], int] | None:
    """Build a 1-lot trial, compute real EV/ROM/Greeks, then size it. Returns
    the final (protection_legs, income_legs, lots), or None on any gate fail.

    ``min_lots`` -- the smallest lot count accepted (MIN_LOTS, or 1 when the mode's
    ``min_lots_one_lot_fallback`` is on; see SellerDesk._min_lots_for).

    ``full_risk_per_trade_pct`` -- see position_sizer.size_position()'s own
    docstring: when ``risk_per_trade_pct`` has already been shrunk by a
    reduced-size multiplier, this lets sizing rescue the trade to exactly 1
    lot if it would fit the caller's full, unreduced budget instead of
    rejecting outright.

    ``ivr`` passes through to build_structure() for low_ivr_mode's tighter
    delta profile (off by default) -- see structure_builder._low_ivr_profile.
    """
    _LOG.debug(
        "evaluate_and_size_received strategy=%s underlying=%s dte=%d options_capital=%.0f "
        "risk_per_trade_pct=%.3f available_margin=%.0f min_rom_pct=%.2f",
        strategy_type,
        getattr(chain, "underlying", "?"),
        dte_value,
        options_capital,
        risk_per_trade_pct,
        available_margin,
        min_rom_pct,
    )
    built = build_structure(strategy_type, chain, 1, ivr=ivr)
    if built is None:
        _LOG.info(
            "seller_desk_no_trade_reason strategy=%s reason=structure_build_failed "
            "(no strikes within delta tolerance for this chain)",
            strategy_type,
        )
        return None
    trial_protection, trial_income = built
    lot_size = chain.lot_size

    max_loss_1lot, max_profit_1lot, net_premium_1lot, direction = estimate_economics(
        strategy_type, trial_protection, trial_income, lot_size, 1
    )
    # Width yields to the risk budget, not the other way round. The wing DELTA alone sets a
    # credit vertical's width -- ~1,800 points on BANKNIFTY, ~35-50k a lot against a 20k (2%)
    # limit -- so sizing rejected it every cycle and the desk never sold premium there
    #. When one lot would not fit even the unreduced budget, pull the protective
    # wing in (the short strike, which earns the premium, keeps its delta).
    # earlier: first try a width at which MIN_LOTS lots fit the (possibly IVR-reduced) budget -- the
    # desk refused NIFTY all day because one lot fitted but two did not; only if no such width can be
    # built, fall back to the old one-lot-at-full-budget width.
    width_cap: float | None = None
    _full_budget = options_capital * (full_risk_per_trade_pct or risk_per_trade_pct) / 100.0
    _min_lot_cap = options_capital * risk_per_trade_pct / 100.0 / MIN_LOTS
    narrowed = None
    if strategy_type in _WIDTH_CAPPED_TYPES and max_loss_1lot > _min_lot_cap:
        narrowed = build_structure(strategy_type, chain, 1, ivr=ivr, max_loss_per_lot=_min_lot_cap)
        if narrowed is not None:
            width_cap = _min_lot_cap
    if narrowed is None and strategy_type in _WIDTH_CAPPED_TYPES and max_loss_1lot > _full_budget:
        narrowed = build_structure(strategy_type, chain, 1, ivr=ivr, max_loss_per_lot=_full_budget)
        if narrowed is not None:
            width_cap = _full_budget
    if narrowed is not None and width_cap is not None:
        trial_protection, trial_income = narrowed
        _wide_loss = max_loss_1lot
        max_loss_1lot, max_profit_1lot, net_premium_1lot, direction = estimate_economics(
            strategy_type, trial_protection, trial_income, lot_size, 1
        )
        _LOG.info(
            "seller_desk_width_narrowed strategy=%s underlying=%s max_loss_1lot %.0f -> %.0f "
            "(budget %.0f) short=%.0f long=%.0f",
            strategy_type,
            getattr(chain, "underlying", "?"),
            _wide_loss,
            max_loss_1lot,
            width_cap,
            trial_income[0].strike,
            trial_protection[0].strike,
        )
    if max_loss_1lot <= 0.0:
        _LOG.info(
            "seller_desk_no_trade_reason strategy=%s reason=degenerate_structure "
            "max_loss_1lot=%.2f",
            strategy_type,
            max_loss_1lot,
        )
        return None

    short_deltas = [abs(leg.delta) for leg in trial_income] or [
        abs(leg.delta) for leg in trial_protection
    ]
    # A directional debit vertical wins only beyond BREAKEVEN; 1-|short delta| is the
    # credit-spread event and overstated it ~0.75 vs ~0.43.
    debit_pop = debit_vertical_pop(
        strategy_type,
        trial_protection,
        trial_income,
        spot=chain.spot,
        iv=chain.atm_iv(),
        dte=dte_value,
    )
    pop = debit_pop if debit_pop is not None else calibrated_pop(strategy_type, short_deltas)
    avg_win, avg_loss, _calibrated_shadow = calibrated_ev_inputs(
        strategy_type, direction, net_premium_1lot, max_profit_1lot, max_loss_1lot
    )
    if _calibrated_shadow is not None and ev_calibration_mode() == "shadow":
        _heuristic_win = (
            (0.5 * net_premium_1lot) if direction == "credit" else (0.6 * max_profit_1lot)
        )
        _heuristic_loss = (1.5 * net_premium_1lot) if direction == "credit" else max_loss_1lot
        _LOG.info(
            "seller_desk_ev_shadow_compare strategy=%s heuristic_ev=%.2f calibrated_ev=%.2f "
            "heuristic_pass=%s calibrated_pass=%s",
            strategy_type,
            compute_ev(pop, _heuristic_win, _heuristic_loss),
            compute_ev(pop, _calibrated_shadow["avg_win"], _calibrated_shadow["avg_loss"]),
            compute_ev(pop, _heuristic_win, _heuristic_loss) > 0.0,
            compute_ev(pop, _calibrated_shadow["avg_win"], _calibrated_shadow["avg_loss"]) > 0.0,
        )
    ev = compute_ev(pop, avg_win, avg_loss)
    if ev <= 0.0:
        _LOG.info(
            "seller_desk_no_trade_reason strategy=%s reason=negative_ev ev=%.2f pop=%.3f "
            "avg_win=%.2f avg_loss=%.2f",
            strategy_type,
            ev,
            pop,
            avg_win,
            avg_loss,
        )
        return None

    if direction == "credit":
        passed_rom, rom_reason = rom_gate(
            net_premium_1lot, max_loss_1lot, dte_value, min_pct=min_rom_pct
        )
        if not passed_rom:
            _LOG.info(
                "seller_desk_no_trade_reason strategy=%s reason=rom_gate_failed detail=%s",
                strategy_type,
                rom_reason,
            )
            return None

    per_lot_greeks = to_rupees(
        _per_lot_greeks(chain, trial_protection, trial_income, 1), chain.spot
    )
    try:
        margin_1lot = await executor.get_order_margin_for_structure(
            trial_protection, trial_income, f"{strategy_type}-sizing-probe"
        )
    except Exception as exc:  # noqa: BLE001 — never trade sized on a fake number if this fails
        _LOG.error(
            "seller_desk_no_trade_reason strategy=%s reason=margin_fetch_failed detail=%s",
            strategy_type,
            exc,
        )
        return None
    if margin_1lot.total_margin <= 0.0 or margin_1lot.total_margin < max_loss_1lot:
        _LOG.error(
            "seller_desk_no_trade_reason strategy=%s reason=implausible_margin real=%.0f "
            "theoretical=%.0f -- refusing rather than trusting a parsing bug",
            strategy_type,
            margin_1lot.total_margin,
            max_loss_1lot,
        )
        return None
    sizing = size_position(
        options_capital,
        risk_per_trade_pct,
        max_loss_1lot,
        margin_per_lot=margin_1lot.total_margin,
        available_margin=available_margin,
        current_greeks=current_greeks,
        per_lot_greeks=per_lot_greeks,
        greeks_budget=greeks_budget,
        margin_safety_pct=margin_safety_pct,
        full_risk_per_trade_pct=full_risk_per_trade_pct,
    )
    if sizing.rejected or sizing.lots < (MIN_LOTS if min_lots is None else min_lots):
        _LOG.info(
            "seller_desk_no_trade_reason strategy=%s reason=sizing_rejected detail=%s lots=%d "
            "max_loss_1lot=%.2f risk_budget=%.2f (capital=%.0f x risk_pct=%.3f)",
            strategy_type,
            sizing.reason,
            sizing.lots,
            max_loss_1lot,
            options_capital * risk_per_trade_pct / 100.0,
            options_capital,
            risk_per_trade_pct,
        )
        return None

    final = build_structure(strategy_type, chain, sizing.lots, ivr=ivr, max_loss_per_lot=width_cap)
    if final is None:
        _LOG.info(
            "seller_desk_no_trade_reason strategy=%s reason=final_structure_build_failed lots=%d",
            strategy_type,
            sizing.lots,
        )
        return None
    _LOG.info(
        "seller_desk_sized strategy=%s underlying=%s lots=%d max_loss_1lot=%.2f ev=%.2f pop=%.3f",
        strategy_type,
        getattr(chain, "underlying", "?"),
        sizing.lots,
        max_loss_1lot,
        ev,
        pop,
    )
    if notes is not None:  # reported by run_cycle once the order outcome is known
        if width_cap is not None:
            notes.append(f"wing narrowed to fit budget (1-lot max loss now Rs{max_loss_1lot:,.0f})")
        if sizing.lots < MIN_LOTS:
            notes.append(f"1-lot fallback ({MIN_LOTS} lots did not fit the risk budget)")
    return final[0], final[1], sizing.lots


_TWO_EXPIRY_TYPES = frozenset({"calendar_spread", "diagonal_spread"})


def _open_max_loss(pos: OpenPosition) -> float:
    """What this open structure can lose. Unknown (no stored max_loss) falls back to the broker
    margin, which overstates it -- never counted as zero. A rolled structure may now be wider than
    at entry, so the larger of the entry figure and the current legs' figure counts."""
    loss = pos.max_loss if pos.max_loss > 0 else pos.entry_margin
    legs = pos.income_legs or pos.protection_legs
    if pos.adjustments_made and legs:
        loss = max(
            loss,
            estimate_economics(
                pos.strategy_type,
                pos.protection_legs,
                pos.income_legs,
                legs[0].lot_size,
                legs[0].lots,
            )[0],
        )
    return loss


def _opt_float(value: object) -> float | None:
    return None if value is None else float(value)  # type: ignore[arg-type]


def _per_lot_greeks_two_expiry(
    near_chain: OptionChain,
    far_chain: OptionChain,
    protection_legs: list[OptionLeg],
    income_legs: list[OptionLeg],
    lots: int,
    *,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
) -> PortfolioGreeks:
    """Same math as _per_lot_greeks, but protection_legs (far/BUY) price off
    far_chain and income_legs (near/SELL) price off near_chain — the two
    expiries have different IV surfaces, so a single by-strike lookup would
    silently zero out one side's Greeks contribution."""
    t_near = days_to_years(near_chain.days_to_expiry)
    t_far = days_to_years(far_chain.days_to_expiry)
    if lots <= 0 or t_near <= 0.0 or t_far <= 0.0:
        return PortfolioGreeks()
    delta = gamma = theta = vega = 0.0
    near_by_strike = {row.strike: row for row in near_chain.strikes}
    far_by_strike = {row.strike: row for row in far_chain.strikes}
    for legs, chain_by_strike, t, sign in (
        (income_legs, near_by_strike, t_near, -1.0),
        (protection_legs, far_by_strike, t_far, 1.0),
    ):
        for leg in legs:
            row = chain_by_strike.get(leg.strike)
            if row is None:
                continue
            iv = row.call_iv if leg.instrument_type == "CE" else row.put_iv
            if iv is None:
                continue
            spot = near_chain.spot  # same underlying, use near_chain's spot consistently
            g = bs_greeks(spot, leg.strike, t, risk_free_rate, iv, leg.instrument_type)
            delta += sign * g["delta"] * leg.lot_size
            gamma += sign * g["gamma"] * leg.lot_size
            theta += sign * g["theta"] * leg.lot_size
            vega += sign * g["vega"] * leg.lot_size
    return PortfolioGreeks(
        net_delta=delta / lots, net_gamma=gamma / lots, net_theta=theta / lots, net_vega=vega / lots
    )


async def evaluate_and_size_two_expiry(
    *,
    strategy_type: str,
    near_chain: OptionChain,
    far_chain: OptionChain,
    options_capital: float,
    risk_per_trade_pct: float,
    margin_safety_pct: float,
    available_margin: float,
    current_greeks: PortfolioGreeks,
    greeks_budget: GreeksBudget,
    directional_bias: float | None,
    executor: OptionsLegExecutor,
    min_lots: int | None = None,
) -> tuple[list[OptionLeg], list[OptionLeg], int] | None:
    """calendar_spread / diagonal_spread counterpart to evaluate_and_size().
    Kept fully separate from the single-chain path — no shared mutable state,
    no signature change to the tested 8-strategy path. Both structures are
    net-debit by construction (far leg bought costs more than near leg sold),
    so estimate_economics()'s existing generic-debit branch (not
    _VERTICAL_OR_WINGED) applies unchanged: max_loss = debit paid, max_profit
    capped at 1.5x debit (same documented simplification already used for
    long_straddle/long_strangle — no expected-move distribution model here).
    No ROM gate: rom_gate() is credit-strategy-specific (same as the existing
    debit-strategy branch in evaluate_and_size, which also skips it)."""
    built = build_two_expiry_structure(strategy_type, near_chain, far_chain, 1, directional_bias)
    if built is None:
        return None
    trial_protection, trial_income = built

    max_loss_1lot, max_profit_1lot, net_premium_1lot, direction = estimate_economics(
        strategy_type, trial_protection, trial_income, near_chain.lot_size, 1
    )
    if max_loss_1lot <= 0.0:
        return None

    short_deltas = [abs(leg.delta) for leg in trial_income] or [
        abs(leg.delta) for leg in trial_protection
    ]
    pop = estimate_pop(short_deltas)
    # calendar_spread/diagonal_spread have no calibration entry (no clean
    # single-expiry BS walk-forward analog — see the learning-engine wiring
    # plan) and always fall back to the heuristic here regardless of mode;
    # wired through the same shared gate anyway so a future calibration
    # effort for these two types needs no second code path.
    avg_win, avg_loss, _ = calibrated_ev_inputs(
        strategy_type, "debit", 0.0, max_profit_1lot, max_loss_1lot
    )
    if compute_ev(pop, avg_win, avg_loss) <= 0.0:
        return None

    per_lot_greeks = to_rupees(
        _per_lot_greeks_two_expiry(near_chain, far_chain, trial_protection, trial_income, 1),
        near_chain.spot,
    )
    try:
        margin_1lot = await executor.get_order_margin_for_structure(
            trial_protection, trial_income, f"{strategy_type}-sizing-probe"
        )
    except Exception as exc:  # noqa: BLE001 — never trade sized on a fake number if this fails
        _LOG.error(
            "seller_desk_no_trade_reason strategy=%s reason=margin_fetch_failed detail=%s",
            strategy_type,
            exc,
        )
        return None
    if margin_1lot.total_margin <= 0.0 or margin_1lot.total_margin < max_loss_1lot:
        _LOG.error(
            "seller_desk_no_trade_reason strategy=%s reason=implausible_margin real=%.0f "
            "theoretical=%.0f -- refusing rather than trusting a parsing bug",
            strategy_type,
            margin_1lot.total_margin,
            max_loss_1lot,
        )
        return None
    sizing = size_position(
        options_capital,
        risk_per_trade_pct,
        max_loss_1lot,
        margin_per_lot=margin_1lot.total_margin,
        available_margin=available_margin,
        current_greeks=current_greeks,
        per_lot_greeks=per_lot_greeks,
        greeks_budget=greeks_budget,
        margin_safety_pct=margin_safety_pct,
    )
    if sizing.rejected or sizing.lots < (MIN_LOTS if min_lots is None else min_lots):
        return None

    final = build_two_expiry_structure(
        strategy_type, near_chain, far_chain, sizing.lots, directional_bias
    )
    if final is None:
        return None
    return final[0], final[1], sizing.lots


class SellerDesk:
    """Ties chain data + every decision/execution/safety module into one
    per-underlying cycle, plus the standing safety-monitoring sweeps."""

    def __init__(
        self,
        selector: StrategySelector,
        event_calendar: EventCalendar,
        executor: OptionsLegExecutor,
        chain_fetcher: ChainFetcher,
        *,
        options_capital: float,
        risk_per_trade_pct: float,
        margin_safety_pct: float,
        greeks_budget: GreeksBudget,
        min_rom_pct: float,
        enabled_strategy_types: set[str] | None = None,
        repo: OptionsRepository | None = None,
        is_paper: bool = True,
        alt_executor: OptionsLegExecutor | None = None,
        executors: dict[str, OptionsLegExecutor] | None = None,
    ) -> None:
        self._selector = selector
        self._event_calendar = event_calendar
        self._executor = executor
        # Executor for the OTHER mode (live when the desk is paper, and vice versa), used
        # only by strategies whose own registry execution_mode differs from the desk's.
        self._alt_executor = alt_executor
        # One executor per orchestrator stack, keyed "paper" / "live:<broker>". When given it
        # is the ONLY source of executors (see _executor_for); None = the legacy pair above.
        self._executors = executors
        # The legacy (global.json) live broker: the primary live executor's broker, used for
        # live strategies with no registry route. Set at boot. None = unknown (legacy callers
        # and tests): treated as "kite", the legacy rule.
        self.live_broker_name: str | None = None
        # config/global.json system.per_broker_equity, set at boot. False = every cap and size
        # below uses the one legacy equity figure, exactly as before. True = a LIVE entry or
        # position is sized and capped on ITS broker's own equity (_equity_key); unknown = 0.
        self.per_broker_equity: bool = False
        # Broker-truth sync (sync_with_broker): one lock per position so the sync never books a
        # leg while a close of that position is placing its order, and the time each live leg was
        # FIRST seen flat at the broker (booked only when a later read confirms it).
        self._pos_locks: dict[str, asyncio.Lock] = {}
        self._flat_seen: dict[tuple[str, str], float] = {}
        # Per-broker only: today's realized P&L and the desk breaker latch per live stack key.
        self._realized_today_by_key: dict[str, float] = {}
        self._entries_halted_keys: dict[str, date] = {}
        self._chain_fetcher = chain_fetcher
        self._options_capital = options_capital
        self._risk_per_trade_pct = risk_per_trade_pct
        self._margin_safety_pct = margin_safety_pct
        self._greeks_budget = greeks_budget
        self._min_rom_pct = min_rom_pct
        self._repo = repo
        self._is_paper = is_paper
        from src.options.structure_builder import implemented_strategy_types  # noqa: PLC0415

        # Only strategies BOTH marked enabled in options_settings.json AND
        # actually implemented by structure_builder are ever candidates —
        # config-enabled-but-unbuilt types (e.g. calendar_spread,
        # protective_put right now) are silently excluded here rather than
        # attempted and failing downstream.
        configured = (
            enabled_strategy_types
            if enabled_strategy_types is not None
            else implemented_strategy_types()
        )
        self._enabled_strategy_types = configured & implemented_strategy_types()
        self.positions: dict[str, OpenPosition] = {}
        # underlying -> (strategy, lots, size notes) of the candidate this cycle is trying to open.
        self._sized: dict[str, tuple[str, int, list[str]]] = {}
        # Serialises "check for a duplicate -> place orders -> register position" so two entries
        # for the same structure can never interleave (earlier duplicate bull_put_spread).
        self._entry_lock = asyncio.Lock()
        # Positions where no order may be sent blindly (OpenPosition.hold_reason): kept OUT of
        # self.positions so no normal sweep acts on them. _resolve_held_positions reconciles a
        # partial close each sweep and resumes it; the operator close also still works.
        self.held_positions: dict[str, OpenPosition] = {}
        self._no_executor_logged: set[str] = set()  # CRITICAL once per position per process
        # Failed operator closes: id -> monotonic time of the last attempt (retry throttle) and
        # the ids already reported CRITICAL (once per id per process).
        self._operator_close_failed_at: dict[str, float] = {}
        self._operator_close_failure_logged: set[str] = set()
        # G9 LLM reviewer (config/global.json llm.options_g9) — lazily built on
        # first use in run_cycle(), same lazy-init pattern as shared["swing_g9_llm"]
        # in orchestrator.py. _g9_llm_loaded distinguishes "not yet attempted" from
        # "attempted, no provider available" (both leave _g9_llm at None).
        self._g9_llm: Any = None
        self._g9_llm_loaded = False
        self._g9_malformed = 0
        # Portfolio-level safety state (options_spec.md 11 / 11.5) -- see
        # sweep_portfolio_risk(). Realized-today is re-seeded from the DB on
        # restore so a restart can't reset the daily-loss breaker. Every figure and latch here
        # is PER MODE (key: is_paper): a paper loss never halts live entries, and vice versa.
        self._realized_day: date | None = None
        self._realized_today_by_mode: dict[bool, float] = {}
        self._entries_halted_by_mode: dict[bool, date] = {}
        self._margin_blocked_by_mode: dict[bool, bool] = {}
        self._gap_blocked_by_mode: dict[bool, bool] = {}
        # Per-STRATEGY daily-loss kill (config/capital.json options.max_loss_per_day_per_strategy,
        # earlier): today's realized loss per (registry strategy, is_paper) (see
        # _registry_strategy_for), and which are halted for today. Both are re-derived from the
        # DB on restore (restore_positions) -- never a silently-forgotten latch.
        self._realized_today_by_strategy: dict[tuple[str, bool], float] = {}
        self._strategy_halted_day: dict[tuple[str, bool], date] = {}
        # Latest market observations per underlying (from chains seen in run_cycle /
        # sweeps): spot, ATM IV, last regime, and the day's first spot/IV for the
        # end-of-day Greeks P&L attribution.
        self._spot: dict[str, float] = {}
        self._atm_iv: dict[str, float] = {}
        self._last_regime: dict[str, str] = {}
        self._day_ref: dict[str, tuple[date, float, float | None]] = {}
        self._attribution_day: date | None = None
        # options_intraday_short_premium runtime state (src/options/short_premium.py); all per-process, all
        # re-derivable (positions come back from the DB, attempts only throttle retries).
        self._short_premium_attempts: dict[date, int] = {}
        self._short_premium_missing: dict[str, int] = {}
        self._short_premium_late_alert: dict[str, bool] = {}
        self._short_premium_missed_day: date | None = None
        self._short_premium_entered_day: date | None = None
        self._short_premium_bg: set[Any] = set()  # background LLM-shadow tasks (kept referenced)
        # Exit what-if recorder inputs (src/analytics/exit_counterfactual.py): the prices the last sweep saw
        # (= the decision price of a sweep exit) and how many sweeps in a row a position's delta was in breach.
        self._last_marks: dict[str, float] = {}
        self._breach_streak: dict[str, int] = {}
        # The expiry-day strangle runs on the same engine under its own name: its own throttle/once-a-day state.
        self._short_premium2_attempts: dict[date, int] = {}
        self._short_premium2_missed_day: date | None = None
        self._short_premium2_entered_day: date | None = None
        self._sensex_straddle_attempts: dict[date, int] = {}
        self._sensex_straddle_missed_day: date | None = None
        self._sensex_straddle_entered_day: date | None = None
        self._nifty_straddle_attempts: dict[date, int] = {}
        self._nifty_straddle_missed_day: date | None = None
        self._nifty_straddle_entered_day: date | None = None
        self._expiry_strangle_attempts: dict[date, int] = {}
        self._expiry_strangle_missed_day: date | None = None
        self._expiry_strangle_entered_day: date | None = None

    @property
    def enabled_strategy_types(self) -> frozenset[str]:
        return frozenset(self._enabled_strategy_types)

    @property
    def is_paper(self) -> bool:
        return self._is_paper

    def _pos_is_paper(self, pos: OpenPosition) -> bool:
        return self._is_paper if pos.is_paper is None else bool(pos.is_paper)

    def _executor_for(self, is_paper: bool, broker: str | None = None) -> Any:
        """Order executor for paper, or for `broker`'s live account (None = the primary live
        broker). None when it is not wired: fail closed, never another broker's executor."""
        from src.brokers.stack_keys import (  # noqa: PLC0415
            LEGACY_LIVE_BROKER,
            primary_live_key,
            stack_key,
        )

        if self._executors is not None:
            if is_paper:
                return self._executors.get(stack_key(True))
            if broker:
                return self._executors.get(stack_key(False, broker))
            key = primary_live_key(self._executors, self.live_broker_name)
            return self._executors.get(key) if key else None
        # Legacy pair: the one live executor trades through live_broker_name only.
        if not is_paper and broker and broker != (self.live_broker_name or LEGACY_LIVE_BROKER):
            return None
        return self._executor if is_paper == self._is_paper else self._alt_executor

    def _live_broker_of(self, broker: str | None) -> str | None:
        """Broker name a live entry through _executor_for(False, broker) is stamped with."""
        from src.brokers.stack_keys import primary_live_key, stack_broker  # noqa: PLC0415

        if broker:
            return broker
        if self._executors is not None:
            key = primary_live_key(self._executors, self.live_broker_name)
            return (stack_broker(key) if key else None) or self.live_broker_name
        return self.live_broker_name

    def _equity_key(self, is_paper: bool, broker: str | None) -> str | None:
        """Stack key whose equity sizes and caps a LIVE entry/position on `broker` when
        per_broker_equity is on; None = the legacy single equity figure (flag off, or paper)."""
        if not self.per_broker_equity or is_paper:
            return None
        return f"live:{self._live_broker_of(broker)}"

    def _pos_equity_key(self, pos: OpenPosition) -> str | None:
        return self._equity_key(self._pos_is_paper(pos), pos.exec_broker)

    @staticmethod
    def _equity_for(key: str | None) -> float:
        """Legacy equity for None; else that broker's last fetched equity, 0.0 when unknown."""
        from src.risk.budget import get_current_equity  # noqa: PLC0415

        return get_current_equity() if key is None else get_current_equity(key)

    def _risk_pct_for(self, key: str | None) -> float:
        """risk_per_trade_pct of options_capital for an entry sized on `key`: the boot figure for
        None (legacy); else capital.json options.max_structure_loss_per_strategy of THAT broker's
        equity re-expressed as a % of options_capital (as the boot figure is), 0 when unknown."""
        if key is None:
            return self._risk_per_trade_pct
        from src.risk.budget import get_budget  # noqa: PLC0415

        equity = self._equity_for(key)
        if equity <= 0 or self._options_capital <= 0:
            return 0.0
        rupees = get_budget().options.max_structure_loss_per_strategy_rupees(equity)
        return rupees / self._options_capital * 100.0

    def _executor_for_position(self, pos: OpenPosition, *, allow_held: bool = False) -> Any:
        """The executor of the position's own mode and broker; None when that broker is not
        wired (logged CRITICAL once per position) or the position is held and this is not the
        operator close (`allow_held`) -- the caller must then place nothing."""
        if pos.hold and not allow_held:
            _LOG.debug(
                "seller_desk_position_on_hold id=%s reason=%s", pos.position_id, pos.hold_reason
            )
            return None
        executor = self._executor_for(self._pos_is_paper(pos), pos.exec_broker)
        if executor is None and pos.position_id not in self._no_executor_logged:
            self._no_executor_logged.add(pos.position_id)
            _LOG.critical(
                "seller_desk_no_executor_for_position id=%s mode=%s broker=%s -- no order "
                "placed (never routed to another broker); retried on the next attempt",
                pos.position_id,
                "paper" if self._pos_is_paper(pos) else "live",
                pos.exec_broker,
            )
            try:
                from src.infrastructure import operator_alerts  # noqa: PLC0415

                operator_alerts.raise_alert(
                    f"Options position {pos.position_id} ({pos.strategy_type}) needs an order "
                    f"but broker {pos.exec_broker or 'paper'} has no executor in this process. "
                    f"Its exits are still evaluated every sweep and are sent as soon as that "
                    f"broker is wired (restart after fixing its login), or close it at the broker.",
                    source=f"options_no_executor:{pos.position_id}",
                    tier="CRITICAL",
                    dedupe_seconds=4 * 3600,
                )
            except Exception as exc:  # noqa: BLE001 -- the CRITICAL log already fired
                _LOG.error("seller_desk_no_executor_alert_failed err=%s", exc)
        return executor

    @staticmethod
    def strategy_broker(name: str, is_paper: bool, crm_ctx: Any) -> str | None:
        """Live broker a strategy's registry route names (None for paper / no usable route:
        the primary live broker; an unusable route is rejected by live_route_rejection)."""
        if is_paper:
            return None
        route = (getattr(crm_ctx, "strategy_routes", None) or {}).get(name)
        return route.broker if route is not None and route.ok else None

    def strategy_is_paper(self, name: str, crm_ctx: Any) -> bool:
        """A desk-hosted strategy's own mode: its registry execution_mode (via
        crm_ctx.strategy_execution_mode), else the desk's mode."""
        mode = (getattr(crm_ctx, "strategy_execution_mode", None) or {}).get(name)
        if mode in ("paper", "live"):
            return bool(mode == "paper")
        return self._is_paper

    def live_route_rejection(self, name: str, crm_ctx: Any) -> str | None:
        """R1 for a strategy already resolved LIVE: the reason it must not trade (its registry
        broker route, crm_ctx.strategy_routes, is not usable), else None. Logged as
        broker_route_rejected. No route entry = the legacy path (the primary live executor). A
        usable route whose broker has no live executor is also rejected (never another
        broker's executor). Never call it for paper."""
        from src.brokers.routing import route_rejection  # noqa: PLC0415

        routes = getattr(crm_ctx, "strategy_routes", None)
        reason = route_rejection(routes, name)
        route = (routes or {}).get(name)
        if reason is None and route is not None and self._executor_for(False, route.broker) is None:
            # Fail closed rather than send real orders to the wrong account.
            reason = f"no live executor for broker {route.broker}"
        if reason is not None:
            _LOG.warning(
                "broker_route_rejected strategy=%s segment=options reason=%s", name, reason
            )
        return reason

    def available_margin(self, broker_available_cash: float | None = None) -> float:
        """Sizing's margin-gate input (options_spec.md §14 margin check).

        In paper mode, the real broker's free cash has nothing to do with
        the ring-fenced paper capital sleeve (options_capital) -- querying
        it live isn't just unnecessary, it can wrongly under/over-constrain
        sizing based on account state the paper sleeve was never meant to
        reflect (found live earlier: options.paper_mode=true was still
        calling broker.get_margins() every cycle). Simulate it instead as
        capital minus margin already committed to this desk's own open
        paper positions -- self-consistent with the sleeve, matches how
        options_capital is used everywhere else. In live mode the real
        broker's free cash IS the authoritative constraint (other segments'
        positions can draw it down too), so the caller-supplied real value
        is used unchanged."""
        if self._is_paper:
            return self.paper_sleeve_margin()  # live positions never draw on the paper sleeve
        return float(broker_available_cash) if broker_available_cash is not None else 0.0

    def paper_sleeve_margin(self) -> float:
        """Paper capital sleeve left for PAPER positions, regardless of the desk's own mode
        (a desk-hosted strategy may be paper while the desk is live)."""
        committed = sum(p.entry_margin for p in self.positions.values() if self._pos_is_paper(p))
        return max(0.0, self._options_capital - committed)

    @staticmethod
    def _min_lots_for(is_paper: bool) -> int:
        """Smallest NRML desk entry for this mode: MIN_LOTS, or 1 when
        ``portfolio_risk.min_lots_one_lot_fallback.<paper|live>`` is true (operator decision)."""
        fallback = _seller_settings.portfolio_risk().get("min_lots_one_lot_fallback") or {}
        return 1 if bool(fallback.get("paper" if is_paper else "live", False)) else MIN_LOTS

    def portfolio_greeks(
        self, is_paper: bool | None = None, *, include_same_day: bool = False
    ) -> PortfolioGreeks:
        """Sum of every open position's entry-time Greeks (per-lot x lots), on the
        RUPEE scale the budgets use (delta x spot/100, gamma x spot^2/100) —
        used as `current` in the pre-trade Greeks budget check. Entry-time,
        not live: positions don't retain refreshed per-leg Greeks. Each position
        is scaled by its own underlying's latest spot. ``is_paper`` = only that mode's
        book (a candidate's budget never counts the other mode's positions). Same-day positions
        (``is_same_day_position``) are left out unless ``include_same_day``: the budget is an
        overnight/carry limit."""
        total = PortfolioGreeks()
        for pos in self.positions.values():
            if is_paper is not None and self._pos_is_paper(pos) != is_paper:
                continue
            if not include_same_day and is_same_day_position(pos):
                continue
            rs = to_rupees(self._native_greeks(pos), self._spot_for(pos))
            total.net_delta += rs.net_delta
            total.net_gamma += rs.net_gamma
            total.net_theta += rs.net_theta
            total.net_vega += rs.net_vega
        return total

    @staticmethod
    def _native_greeks(pos: OpenPosition) -> PortfolioGreeks:
        g = pos.entry_greeks
        n = pos.lots
        return PortfolioGreeks(g.net_delta * n, g.net_gamma * n, g.net_theta * n, g.net_vega * n)

    def _spot_for(self, pos: OpenPosition) -> float:
        """Best available spot for a position: latest chain, else its entry spot, else
        the mean income-leg strike (a restored position before any chain is seen)."""
        spot = self._spot.get(pos.underlying) or pos.entry_spot
        if spot:
            return spot
        strikes = [leg.strike for leg in (pos.income_legs or pos.protection_legs)]
        return sum(strikes) / len(strikes) if strikes else 0.0

    def _observe_chain(self, underlying: str, chain: OptionChain, today: date) -> None:
        self._spot[underlying] = chain.spot
        iv = chain.atm_iv()
        if iv is not None:
            self._atm_iv[underlying] = iv
        ref = self._day_ref.get(underlying)
        if ref is None or ref[0] != today:
            self._day_ref[underlying] = (today, chain.spot, iv)

    async def restore_positions(self) -> int:
        """Reconstruct self.positions from options_positions rows written by
        a prior process (options_positions table existed unused until this
        wiring — a launcher restart used to lose all seller-desk position
        tracking). No-op when no repo was injected (e.g. DB unavailable)."""
        if self._repo is None:
            return 0
        # Every LIVE row comes back, whatever the desk's default mode and whichever broker holds
        # it, and every PAPER row too: each comes back in its OWN mode (the row's is_paper),
        # never the desk's, so flipping the desk paper<->live never orphans an open position.
        # Only a partial close or an already-expired live contract comes back ON HOLD
        # (_hold_reason); everything else is fully managed.
        today = datetime.now(_IST).date()
        held: list[OpenPosition] = []
        rows = list(await self._repo.load_open_positions(is_paper=None))
        for row in rows:
            raw_legs: Any = row["legs"]
            legs: dict[str, Any] = json.loads(raw_legs) if isinstance(raw_legs, str) else raw_legs
            raw_net_credit = row["net_credit"]
            net_credit = float(raw_net_credit) if raw_net_credit is not None else 0.0  # type: ignore[arg-type]
            raw_entry_margin = row["entry_margin"]
            position_id = str(row["position_id"])
            self.positions[position_id] = OpenPosition(
                position_id=position_id,
                underlying=str(row["underlying"]),
                strategy_type=str(row["strategy_type"]),
                direction="credit" if net_credit > 0 else "debit",
                protection_legs=[OptionLeg(**leg) for leg in legs.get("protection", [])],
                income_legs=[OptionLeg(**leg) for leg in legs.get("income", [])],
                entry_premium=net_credit,
                entry_margin=float(raw_entry_margin) if raw_entry_margin is not None else 0.0,  # type: ignore[arg-type]
                max_loss=_opt_float(row.get("max_loss")) or 0.0,
                expiry=cast("date", row["expiry"]),
                entered_at=cast("datetime", row["opened_at"]),
                adjustments_made=int(row.get("adjustments_count", 0) or 0),  # type: ignore[call-overload]
                entry_regime=cast("str | None", row.get("entry_regime")),
                entry_atm_iv=_opt_float(row.get("entry_atm_iv")),
                entry_spot=_opt_float(row.get("entry_spot")),
                entry_short_delta=_opt_float(row.get("entry_short_delta")),
                was_breached=bool(row.get("was_breached", False)),
                peak_unrealized_pnl=_opt_float(row.get("peak_unrealized_pnl")),
                is_paper=bool(row.get("is_paper", self._is_paper)),
                closed_legs=list(legs.get("closed", [])),
                meta=dict(legs.get("meta", {})),
                entry_greeks=PortfolioGreeks(
                    net_delta=float(row.get("entry_delta") or 0.0),  # type: ignore[arg-type]
                    net_gamma=float(row.get("entry_gamma") or 0.0),  # type: ignore[arg-type]
                    net_theta=float(row.get("entry_theta") or 0.0),  # type: ignore[arg-type]
                    net_vega=float(row.get("entry_vega") or 0.0),  # type: ignore[arg-type]
                ),
                # NULL on a live row = the legacy rule (Kite); paper carries no broker.
                exec_broker=(
                    None
                    if bool(row.get("is_paper", self._is_paper))
                    else str(row.get("exec_broker") or "kite")
                ),
            )
            pos = self.positions[position_id]
            pos.hold_reason = self._hold_reason(row, pos, today)
            if pos.hold:
                self.held_positions[position_id] = self.positions.pop(position_id)
                held.append(pos)
        self._alert_held(held)
        try:
            for _mode in (True, False):
                self._realized_today_by_mode[_mode] = await self._repo.realized_pnl_closed_on(
                    today, is_paper=_mode
                )
            self._realized_day = today
        except Exception as exc:  # noqa: BLE001 — breaker seed is best-effort
            _LOG.warning("seller_desk_realized_seed_failed err=%s", exc)
            from src.infrastructure import operator_alerts  # noqa: PLC0415

            operator_alerts.raise_alert(
                f"Seller desk could not load today's realised P&L for the desk-wide daily-loss breaker -- it starts "
                f"from 0 after this restart (losses booked earlier today are not counted). err={exc}",
                source="seller_desk_realized_seed_failed",
            )
        try:
            await self._seed_strategy_daily_loss(today)
        except Exception as exc:  # noqa: BLE001 — breaker seed is best-effort
            _LOG.warning("seller_desk_strategy_realized_seed_failed err=%s", exc)
            from src.infrastructure import operator_alerts  # noqa: PLC0415

            operator_alerts.raise_alert(
                f"Seller desk could not load today's realised P&L for the per-strategy daily-loss caps -- it starts "
                f"from 0 after this restart (losses booked earlier today are not counted). err={exc}",
                source="seller_desk_strategy_realized_seed_failed",
            )
        if rows:
            _LOG.info("seller_desk_positions_restored count=%d", len(rows))
        return len(rows)

    def _hold_reason(self, row: dict[str, Any], pos: OpenPosition, today: date) -> str | None:
        """Why a restored row must not get normal automatic orders, else None (fully managed,
        whatever the desk's mode). A position whose broker has no executor is still managed:
        its exits are evaluated and alerted (_executor_for_position), never held."""
        if self._executor_for(self._pos_is_paper(pos), pos.exec_broker) is None:
            pos.broker_unwired = True
        if pos.meta.get("hold_reason") == "partial_close" or pos.meta.get("close_sent"):
            # A close failed part-way, or the process died mid-close: the close is resumed by
            # _resolve_held_positions once the open legs are known (never re-sends a sent leg).
            return "partial_close"
        if not bool(row.get("is_paper", self._is_paper)) and pos.expiry < today:
            return "expired_live_row"  # settled by the exchange: no order can exit it
        return None

    def _alert_held(self, held: list[OpenPosition]) -> None:
        """CRITICAL log per held position, and ONE operator alert per restore summarising them."""
        if not held:
            return
        for pos in held:
            _LOG.critical(
                "seller_desk_position_restored_on_hold id=%s type=%s mode=%s broker=%s "
                "expiry=%s reason=%s -- no blind orders: a partial close is reconciled with "
                "the broker and resumed automatically; an expired live row needs settling",
                pos.position_id,
                pos.strategy_type,
                "paper" if self._pos_is_paper(pos) else "live",
                pos.exec_broker,
                pos.expiry,
                pos.hold_reason,
            )
        items = "; ".join(
            f"{p.position_id} ({p.strategy_type}, "
            f"mode={'paper' if self._pos_is_paper(p) else 'live'} broker={p.exec_broker or '-'}, "
            f"{p.hold_reason})"
            for p in held
        )
        try:
            from src.infrastructure import operator_alerts  # noqa: PLC0415

            operator_alerts.raise_alert(
                f"{len(held)} options positions restored ON HOLD -- partial closes are "
                f"reconciled with the broker and resumed automatically each sweep; an expired "
                f"live row is already settled by the exchange: verify at the broker and close "
                f"it via operator_actions.close_position_ids: {items}",
                source="options_positions_on_hold",
                tier="CRITICAL",
                dedupe_seconds=4 * 3600,
            )
        except Exception as exc:  # noqa: BLE001 -- the CRITICAL logs already fired
            _LOG.error("seller_desk_on_hold_alert_failed err=%s", exc)

    async def reconcile_duplicate_positions(self) -> int:
        """DB-level backstop for the "at most max_strategies_per_index OPEN
        strategies per index" invariant that run_cycle's in-memory guard enforces going
        forward -- called once per orchestrator cycle, before any underlying
        is evaluated for a new trade. Catches the case the in-memory guard
        can't: self.positions and the DB having drifted apart (e.g. a process
        running stale pre-guard code, as happened earlier -- 60 duplicate
        NIFTY positions accumulated over 6.5 hours before anyone noticed).
        No-op when no repo was injected. Returns the number deleted."""
        if self._repo is None:
            return 0
        deleted_ids = await self._repo.delete_duplicate_open_positions(
            is_paper=self._is_paper,
            keep_per_underlying=max(1, _seller_settings.max_strategies_per_index()),
            exclude_strategy_types=sorted(OWN_SLOT_TYPES),
            # A held row is a real position awaiting the operator: it never counts towards the
            # allowance (it must not make a newer row a "duplicate") and is never deleted.
            exclude_position_ids=sorted(self.held_positions),
        )
        for position_id in deleted_ids:
            self.held_positions.pop(position_id, None)
            self.positions.pop(position_id, None)
        if deleted_ids:
            _LOG.warning(
                "seller_desk_duplicates_auto_deleted count=%d ids=%s",
                len(deleted_ids),
                deleted_ids,
            )
        return len(deleted_ids)

    async def run_cycle(self, underlying: str, **kwargs: Any) -> OpenPosition | None:
        """One decision cycle for one underlying (see ``_run_cycle_inner``), plus the why-no-trade record:
        the refusals logged during the cycle are captured and the outcome is upserted to
        options_desk_status (migration 096) for the Options tab; a whole hour of refusals since the
        first one, with no entry, raises one Alerts-tab + Telegram message per day."""
        token = _CYCLE_REASONS.set([])
        opened: OpenPosition | None = None
        try:
            opened = await self._run_cycle_inner(underlying, **kwargs)
        finally:
            reasons = _CYCLE_REASONS.get() or []
            _CYCLE_REASONS.reset(token)
            try:
                self._report_sizing(underlying, opened, reasons)
                await self._record_cycle_outcome(underlying, opened, reasons, kwargs.get("now"))
            except Exception as exc:  # noqa: BLE001 -- status recording must never affect trading
                _LOG.warning(
                    "seller_desk_status_record_failed underlying=%s err=%s", underlying, exc
                )
        return opened

    def _report_sizing(
        self, underlying: str, opened: OpenPosition | None, reasons: list[str]
    ) -> None:
        """The size-adjust alert, sent only once the outcome is known: "sized N lots" used to go out
        even when a later gate refused the order (operator decision)."""
        sized = self._sized.pop(underlying, None)
        if sized is None or not sized[2]:
            return
        from src.infrastructure import operator_alerts  # noqa: PLC0415

        strategy_type, lots, notes = sized
        und = underlying.split(":")[-1]
        head = f"Seller desk {und} {strategy_type}: "
        if opened is not None:
            text = f"{head}entered {lots} lot(s) -- " + "; ".join(notes)
            source = f"seller_desk_size_adjust:{und}:{strategy_type}"
        else:
            reason = reasons[-1] if reasons else "see the log"
            text = f"{head}not entered -- {reason[:300]}"
            source = f"seller_desk_not_entered:{und}:{strategy_type}"
        operator_alerts.raise_alert(
            text,
            source=source,
            tier="INFO",
            dedupe_seconds=6 * 3600,
            push=False,
            display=alert_display.for_desk_text(text, alert_display.mode_of(self._is_paper)),
        )

    async def _record_cycle_outcome(
        self,
        underlying: str,
        opened: OpenPosition | None,
        reasons: list[str],
        now: datetime | None,
    ) -> None:
        now = now or datetime.now(_IST)
        day = now.astimezone(_IST).date()
        book = "paper" if self._is_paper else "live"
        store: dict[tuple[str, str], dict[str, Any]] = self.__dict__.setdefault("_desk_status", {})
        st = store.get((underlying, book))
        if st is None or st.get("day") != day:
            st = {
                "day": day,
                "refused_cycles": 0,
                "first_refused_at": None,
                "last_reason": None,
                "last_at": None,
                "last_entry_at": None,
                "alerted": False,
            }
            store[(underlying, book)] = st
        st["last_at"] = now
        if opened is not None:
            st.update(last_entry_at=now, first_refused_at=None, last_reason="entered")
        else:
            reason = reasons[-1] if reasons else "no candidate qualified"
            waiting = expiry_window_wait(reasons, day)
            st["last_reason"] = (waiting or reason)[:500]
            # an underlying that already holds its structure is not a refused free slot, one waiting for an
            # expiry to enter its DTE band is not refused either, and an operator kill-switch pause has its own
            # banner (no count, no alert for any of them)
            paused = bool(reasons) and all(_kill_switch.KILL_REASON in r for r in reasons)
            if waiting is None and not paused and not any("already_open" in r for r in reasons):
                st["refused_cycles"] += 1
                st["first_refused_at"] = st["first_refused_at"] or now
                waited = (now - st["first_refused_at"]).total_seconds() / 60.0
                if waited >= NO_TRADE_ALERT_MINUTES and not st["alerted"]:
                    from src.infrastructure import operator_alerts  # noqa: PLC0415

                    text = (
                        f"Seller desk ({book}) {underlying}: no entry for {waited:.0f} min, "
                        f"{st['refused_cycles']} cycles refused today. Last reason: {st['last_reason'][:300]}"
                    )
                    st["alerted"] = operator_alerts.raise_alert(
                        text,
                        display=alert_display.for_desk_text(text, book.upper()),
                        source=f"seller_desk_no_trade_day:{underlying}:{book}:{day}",
                        tier="WARNING",
                        dedupe_seconds=86400,
                        push_title="SELLER DESK",
                    )
        repo = getattr(self, "_repo", None)
        if repo is not None and hasattr(repo, "save_desk_status"):
            await repo.save_desk_status(day, underlying, book, st)

    async def _run_cycle_inner(
        self,
        underlying: str,
        *,
        regime: str,
        ivr: float | None,
        term_structure: str | None,
        today: date,
        now: datetime,
        expiry_calendar: dict[str, list[date]],
        available_margin: float,
        is_iron_condor_hint: bool = False,
        directional_bias: float | None = None,
        vix: float | None = None,
        crm: CentralRiskManager | None = None,
        crm_ctx: CRMContext | None = None,
    ) -> OpenPosition | None:
        """One full decision cycle for one underlying. Returns the opened
        position, or None if nothing qualified / everything was gated out.

        Every candidate structure that clears sizing is still routed through
        ``crm.evaluate()`` (src/risk/crm.py G0-G10) before any order is
        placed, via src/options/seller_crm_adapter.py -- same risk pipeline
        every other live-trading engine in this system goes through.
        ``crm``/``crm_ctx`` are required for a live cycle to place anything;
        if either is missing this method fails closed (skips the trade,
        never silently bypasses CRM).

        Each candidate strategy type gets its OWN chain, fetched at its own
        DTE band (options_spec.md §6) — an Iron Condor (30-45 DTE) and an
        Iron Butterfly (14-21 DTE) are never evaluated against the same
        nearest-expiry chain. Bug fix: an earlier version reused one
        nearest-expiry chain for every candidate regardless of its target
        DTE band, which would have entered every strategy off whatever
        expiry happened to be nearest — often a weekly, far too close to
        expiry for e.g. an Iron Condor.

        The pre-entry DTE check itself is against a freshly fetched REAL
        chain's expiry, not the nse_expiry_calendar.json placeholder --
        found live earlier: that file is explicitly flagged as
        unverified weekday-generated data (still lists BANKNIFTY/FINNIFTY
        as weekly) and disagrees with the real NFO instrument dump (both
        actually ~monthly), which let this check wrongly ALLOW entry
        against a near-dated expiry that doesn't exist, only for every
        real per-strategy chain fetch below to then correctly reject.
        """
        self._last_regime[underlying] = regime
        nearest_chain = await self._chain_fetcher.fetch_tier1(underlying)
        if nearest_chain is None:
            _LOG.info(
                "seller_desk_pre_entry_blocked underlying=%s reason=no_chain_data", underlying
            )
            return None
        self._observe_chain(underlying, nearest_chain, today)
        self._schedule_structure_shadow(
            underlying,
            regime=regime,
            ivr=ivr,
            term_structure=term_structure,
            vix=vix,
            today=today,
            expiry_calendar=expiry_calendar,
        )
        # The min-entry-DTE gate is applied per strategy below, against the
        # expiry that strategy would actually trade -- NOT the nearest expiry
        # here. Gating on the nearest (a NIFTY weekly 0-1 DTE on Mon/Tue) blocked
        # NIFTY outright even though every candidate trades a 10+ DTE expiry.

        # self.positions only ever holds currently-open positions (removed on
        # close in _close_position, restored from options_positions on
        # restart) -- a plain underlying match is enough to know one is
        # already open. Without this, every 5-min loop cycle re-evaluated and
        # opened ANOTHER structure on the same underlying: 4 identical
        # bull_put_spread positions were opened on NIFTY within ~19 minutes
        # because nothing here ever consulted self.positions before building
        # a new one.
        _per_und = _seller_settings.max_strategies_per_index()
        # The expiry-day fly has its own slot: it never uses up a desk slot.
        # A held row of the desk's own mode is still a real open position on this index, so it
        # keeps its slot (conservative); a held row of the other mode never touches this sleeve.
        _open_here = sum(
            1
            for p in self.positions.values()
            if p.underlying == underlying
            and p.strategy_type not in (EXPIRY_DAY_TYPE, WEEKLY_CONDOR_TYPE)
            and self._pos_is_paper(p) == self._is_paper  # slots are per mode
        ) + sum(
            1
            for p in self.held_positions.values()
            if p.underlying == underlying
            and p.strategy_type not in (EXPIRY_DAY_TYPE, WEEKLY_CONDOR_TYPE)
            and self._pos_is_paper(p) == self._is_paper
        )
        if _per_und > 0 and _open_here >= _per_und:
            _LOG.info(
                "seller_desk_already_open underlying=%s open_strategies=%d "
                "max_strategies_per_index=%d",
                underlying,
                _open_here,
                _per_und,
            )
            return None

        blocked_reason = self.entries_blocked_reason(today, available_margin, self._is_paper)
        if blocked_reason is not None:
            _LOG.warning(
                "seller_desk_entries_blocked underlying=%s reason=%s", underlying, blocked_reason
            )
            return None
        _strat_halted = self.strategy_halted_reason(DESK_OWN_STRATEGY_NAME, today, self._is_paper)
        if _strat_halted is not None:
            _LOG.warning(
                "seller_desk_entries_blocked underlying=%s reason=%s", underlying, _strat_halted
            )
            return None
        if not self._is_paper and self.live_route_rejection(DESK_OWN_STRATEGY_NAME, crm_ctx):
            return None
        _route_broker = self.strategy_broker(DESK_OWN_STRATEGY_NAME, self._is_paper, crm_ctx)
        executor = self._executor_for(self._is_paper, _route_broker)
        _eq_key = self._equity_key(self._is_paper, _route_broker)
        _risk_pct = self._risk_pct_for(_eq_key)
        if executor is None:
            _LOG.error(
                "seller_desk_no_executor_for_mode underlying=%s mode=%s -- refusing (that "
                "mode's broker is not wired)",
                underlying,
                "paper" if self._is_paper else "live",
            )
            return None

        candidates = [
            c
            for c in self._selector.candidates(
                regime, ivr, term_structure=term_structure, directional_bias=directional_bias
            )
            if c in self._enabled_strategy_types
        ]
        blackout = await self._event_calendar.selling_blocked(
            underlying, now, is_iron_condor=is_iron_condor_hint
        )
        if blackout.blocked:
            from src.options.strategy_selector import is_debit_type  # noqa: PLC0415

            candidates = [c for c in candidates if is_debit_type(c)]
            _LOG.info(
                "seller_desk_selling_blocked underlying=%s reason=%s", underlying, blackout.reason
            )

        _LOG.info(
            "seller_desk_cycle_start underlying=%s regime=%s ivr=%s candidates=%s",
            underlying,
            regime,
            f"{ivr:.1f}" if ivr is not None else "None",
            candidates,
        )

        best: tuple[str, list[OptionLeg], list[OptionLeg], int, OptionChain] | None = None
        notes: list[str] = []
        best_score = float("-inf")
        for strategy_type in candidates:
            same_side = self._same_direction_open(strategy_type)
            if same_side:
                _LOG.info(
                    "seller_desk_no_trade_reason strategy=%s reason=correlated_same_direction_open "
                    "underlying=%s open=%s",
                    strategy_type,
                    underlying,
                    same_side,
                )
                continue
            if strategy_type in _TWO_EXPIRY_TYPES:
                expiries = select_calendar_expiries(today, expiry_calendar, underlying)
                if expiries is None:
                    continue
                sell_expiry, buy_expiry = expiries
                near_dte = compute_dte(sell_expiry, today)
                far_dte = compute_dte(buy_expiry, today)
                tier2 = await self._chain_fetcher.fetch_tier2(underlying, [near_dte, far_dte])
                near_chain = tier2.get(near_dte)
                far_chain = tier2.get(far_dte)
                if near_chain is None or far_chain is None:
                    continue
                allowed, reason = pre_entry_dte_check_from_expiry(near_chain.expiry.date(), today)
                if not allowed:
                    _LOG.info(
                        "seller_desk_pre_entry_blocked underlying=%s strategy=%s reason=%s",
                        underlying,
                        strategy_type,
                        reason,
                    )
                    continue
                _dup = self._open_duplicate_ids(
                    underlying, strategy_type, near_chain.expiry.date(), self._is_paper
                )
                if _dup:
                    _LOG.info(
                        "seller_desk_no_trade_reason strategy=%s reason=duplicate_open_structure "
                        "underlying=%s expiry=%s open=%s",
                        strategy_type,
                        underlying,
                        near_chain.expiry.date(),
                        _dup,
                    )
                    continue
                sized = await evaluate_and_size_two_expiry(
                    strategy_type=strategy_type,
                    near_chain=near_chain,
                    far_chain=far_chain,
                    options_capital=self._options_capital,
                    risk_per_trade_pct=_risk_pct,
                    margin_safety_pct=self._margin_safety_pct,
                    available_margin=available_margin,
                    current_greeks=self.portfolio_greeks(self._is_paper),
                    greeks_budget=self._greeks_budget,
                    directional_bias=directional_bias,
                    executor=executor,
                    min_lots=self._min_lots_for(self._is_paper),
                )
                if sized is None:
                    continue
                protection_legs, income_legs, lots = sized
                _, _, net_premium, _direction = estimate_economics(
                    strategy_type, protection_legs, income_legs, near_chain.lot_size, lots
                )
                score = abs(net_premium)
                if score > best_score:
                    best_score = score
                    best = (strategy_type, protection_legs, income_legs, lots, near_chain)
                continue

            from src.options.expiry_selector import dte_band  # noqa: PLC0415

            lo_dte, hi_dte = dte_band(strategy_type, ivr=ivr)
            tier2 = await self._chain_fetcher.fetch_tier2(underlying, [lo_dte])
            strategy_chain = tier2.get(lo_dte)
            if strategy_chain is None:
                _LOG.info(
                    "seller_desk_no_trade_reason strategy=%s reason=no_chain_for_dte_bucket "
                    "underlying=%s lo_dte=%d",
                    strategy_type,
                    underlying,
                    lo_dte,
                )
                continue
            strategy_dte = compute_dte(strategy_chain.expiry.date(), today)
            if not (lo_dte <= strategy_dte <= hi_dte):
                # The nearest expiry >= lo_dte overshot the band entirely
                # (e.g. next available expiry is 60 DTE for a 30-45 band).
                _LOG.info(
                    "seller_desk_no_trade_reason strategy=%s reason=expiry_out_of_band "
                    "underlying=%s nearest_expiry_dte=%d band=(%d,%d)",
                    strategy_type,
                    underlying,
                    strategy_dte,
                    lo_dte,
                    hi_dte,
                )
                continue
            allowed, reason = pre_entry_dte_check_from_expiry(strategy_chain.expiry.date(), today)
            if not allowed:
                _LOG.info(
                    "seller_desk_pre_entry_blocked underlying=%s strategy=%s reason=%s",
                    underlying,
                    strategy_type,
                    reason,
                )
                continue
            _dup = self._open_duplicate_ids(
                underlying, strategy_type, strategy_chain.expiry.date(), self._is_paper
            )
            if _dup:
                _LOG.info(
                    "seller_desk_no_trade_reason strategy=%s reason=duplicate_open_structure "
                    "underlying=%s expiry=%s open=%s",
                    strategy_type,
                    underlying,
                    strategy_chain.expiry.date(),
                    _dup,
                )
                continue

            size_mult = sizing_multiplier(strategy_type, ivr, regime=regime)
            if size_mult != 1.0:
                _LOG.info(
                    "seller_desk_reduced_size underlying=%s strategy=%s ivr=%.1f mult=%.2f",
                    underlying,
                    strategy_type,
                    ivr if ivr is not None else float("nan"),
                    size_mult,
                )
            candidate_notes: list[str] = []
            sized = await evaluate_and_size(
                strategy_type=strategy_type,
                chain=strategy_chain,
                options_capital=self._options_capital,
                risk_per_trade_pct=_risk_pct * size_mult,
                margin_safety_pct=self._margin_safety_pct,
                available_margin=available_margin,
                current_greeks=self.portfolio_greeks(self._is_paper),
                greeks_budget=self._greeks_budget,
                dte_value=strategy_dte,
                min_rom_pct=self._min_rom_pct,
                executor=executor,
                ivr=ivr,
                full_risk_per_trade_pct=_risk_pct,
                min_lots=self._min_lots_for(self._is_paper),
                notes=candidate_notes,
            )
            if sized is None:
                continue
            protection_legs, income_legs, lots = sized
            _, _, net_premium, _direction = estimate_economics(
                strategy_type, protection_legs, income_legs, strategy_chain.lot_size, lots
            )
            score = abs(net_premium)  # simplest ranking: largest real premium among qualifiers
            if score > best_score:
                best_score = score
                best = (strategy_type, protection_legs, income_legs, lots, strategy_chain)
                notes = candidate_notes

        if best is None:
            _LOG.info("seller_desk_cycle_no_trade underlying=%s", underlying)
            return None
        strategy_type, protection_legs, income_legs, lots, chain = best

        # Computed up-front (pure math, no I/O) so CRM sees the structure's
        # real pre-trade economics before any order is placed.
        max_loss, max_profit, net_premium, direction = estimate_economics(
            strategy_type, protection_legs, income_legs, chain.lot_size, lots
        )
        _risk_blocked = self.shared_risk_ceiling_reason(max_loss, equity_key=_eq_key)
        if _risk_blocked is not None:
            fit = self._lots_within_shared_risk(max_loss / lots, _eq_key)
            if not self._min_lots_for(self._is_paper) <= fit < lots:
                _LOG.info(
                    "seller_desk_no_trade_reason strategy=%s reason=%s",
                    strategy_type,
                    _risk_blocked,
                )
                return None
            notes.append(f"{lots}->{fit} lots to fit the shared risk room")
            _LOG.info(
                "seller_desk_lots_fit strategy=%s underlying=%s lots=%d->%d detail=%s",
                strategy_type,
                underlying,
                lots,
                fit,
                _risk_blocked,
            )
            protection_legs = [replace(g, lots=g.lots // lots * fit) for g in protection_legs]
            income_legs = [replace(g, lots=g.lots // lots * fit) for g in income_legs]
            lots = fit
            max_loss, max_profit, net_premium, direction = estimate_economics(
                strategy_type, protection_legs, income_legs, chain.lot_size, lots
            )
        self._sized[underlying] = (strategy_type, lots, notes)
        signal_id = f"SELLER-{uuid.uuid4().hex[:10].upper()}"

        if crm is None or crm_ctx is None:
            # Fail closed: no CRM wired into this call must never mean "skip
            # risk gating" -- that is the exact bypass this retrofit fixes.
            _LOG.warning(
                "seller_desk_crm_unavailable underlying=%s strategy=%s -- skipping cycle "
                "(no crm/crm_ctx passed to run_cycle)",
                underlying,
                strategy_type,
            )
            return None

        crm_signal = build_seller_crm_signal(
            signal_id=signal_id,
            underlying=underlying,
            strategy_type=strategy_type,
            lots=lots,
            max_loss=max_loss,
            max_profit=max_profit,
            regime=regime,
            vix=vix if vix is not None else 15.0,
        )

        if not self._crm_precheck(crm, crm_signal, crm_ctx, lots, underlying):
            return None
        if not await self._g9_review(
            crm_signal,
            crm_ctx,
            underlying=underlying,
            strategy_type=strategy_type,
            regime=regime,
            max_loss=max_loss,
            max_profit=max_profit,
            lots=lots,
            vix=vix,
        ):
            return None

        self._stamp_open_strategies(crm_ctx)
        decision = crm.evaluate(crm_signal, crm_ctx)
        log_gate_decisions(crm_signal, decision)
        if not decision.approved or decision.final_quantity <= 0:
            _LOG.info(
                "seller_desk_crm_blocked underlying=%s strategy=%s gate=%s reason=%s",
                underlying,
                strategy_type,
                decision.blocking_gate,
                decision.blocking_reason,
            )
            return None
        if decision.final_quantity < lots:
            # G8 wants to size this down (e.g. remaining daily risk budget <
            # the full structure). The legs here are already built for
            # `lots` -- resizing a built multi-leg structure to fewer lots
            # isn't a simple quantity edit (strikes/legs would need
            # rebuilding), so this cycle is skipped rather than partially
            # executed at an untested size. A structure_builder-aware resize
            # is a candidate follow-up, not required for this phase.
            _LOG.info(
                "seller_desk_crm_sized_down underlying=%s strategy=%s crm_qty=%d built_lots=%d "
                "-- skipping (full-size structure only)",
                underlying,
                strategy_type,
                decision.final_quantity,
                lots,
            )
            return None

        opened = await self._execute_and_record(
            underlying=underlying,
            strategy_type=strategy_type,
            protection_legs=protection_legs,
            income_legs=income_legs,
            lots=lots,
            chain=chain,
            net_premium=net_premium,
            max_loss=max_loss,
            max_profit=max_profit,
            direction=direction,
            signal_id=signal_id,
            regime=regime,
            today=today,
            now=now,
            broker=_route_broker,
        )
        if opened is not None and strategy_type in _WIDTH_CAPPED_TYPES:
            self._schedule_direction_shadow(
                opened, chain, regime=regime, ivr=ivr, directional_bias=directional_bias, vix=vix
            )
        return opened

    def _schedule_direction_shadow(
        self,
        pos: OpenPosition,
        chain: OptionChain,
        *,
        regime: str,
        ivr: float | None,
        directional_bias: float | None,
        vix: float | None,
    ) -> None:
        """Log an LLM expiry-direction forecast beside a just-opened credit spread (research only,
        never gates or delays the trade -- see direction_shadow.py)."""
        if not _seller_settings.direction_shadow().get("enabled", False) or not pos.income_legs:
            return
        import asyncio  # noqa: PLC0415

        from src.options import direction_shadow  # noqa: PLC0415

        ctx = direction_shadow.build_context(
            self,
            underlying=pos.underlying,
            strategy_type=pos.strategy_type,
            regime=regime,
            ivr=ivr,
            directional_bias=directional_bias,
            vix=vix,
            short_strike=pos.income_legs[0].strike,
            spot=chain.spot,
            expiry=pos.expiry.isoformat(),
            dte=chain.days_to_expiry,
        )
        task = asyncio.create_task(direction_shadow.record_forecast(self, ctx, pos.position_id))
        self._short_premium_bg.add(task)
        task.add_done_callback(self._short_premium_bg.discard)

    def _schedule_structure_shadow(
        self,
        underlying: str,
        *,
        regime: str,
        ivr: float | None,
        term_structure: str | None,
        vix: float | None,
        today: date,
        expiry_calendar: dict[str, list[date]],
    ) -> None:
        """Record today's condor/butterfly/calendar + spread-control snapshots (research only,
        never gates, delays or opens anything -- see structure_shadow.py)."""
        if not _seller_settings.structure_shadow().get("enabled", False):
            return
        import asyncio  # noqa: PLC0415

        from src.options import structure_shadow  # noqa: PLC0415

        task = asyncio.create_task(
            structure_shadow.record_cycle(
                self,
                underlying=underlying,
                regime=regime,
                ivr=ivr,
                term_structure=term_structure,
                vix=vix,
                today=today,
                expiry_calendar=expiry_calendar,
            )
        )
        self._short_premium_bg.add(task)
        task.add_done_callback(self._short_premium_bg.discard)

    def _stamp_open_strategies(self, crm_ctx: Any) -> None:
        """Tell CRM G7 how many option STRATEGIES are open in this desk's mode. Before
        earlier nothing ever filled this count, so G7 always saw 0 and the
        max_open_strategies cap (then max_open_options_positions) never blocked."""
        counts = getattr(crm_ctx, "mode_engine_open_positions", None)
        if isinstance(counts, dict):
            for mode_paper in (True, False):
                counts[f"{'paper' if mode_paper else 'live'}:options"] = sum(
                    1
                    for p in self.positions.values()
                    if self._pos_is_paper(p) == mode_paper
                    and p.strategy_type
                    not in (EXPIRY_DAY_TYPE, WEEKLY_CONDOR_TYPE, *SHORT_PREMIUM_TYPES, BUYER_TYPE)
                )
        self._stamp_daily_loss(crm_ctx)

    def _stamp_daily_loss(self, crm_ctx: Any) -> None:
        """Tell CRM G1/G8 today's REALIZED options loss, in this desk's own mode -- a
        magnitude (0 when the day is net flat or positive, never negative). Distinct from
        and a lighter-weight companion to sweep_portfolio_risk's daily_loss_halt_pct,
        which also counts open mark-to-market and is checked every sweep cycle, not just
        at entry time (options_settings.json portfolio_risk block's own note already
        describes this split). Before earlier this field was never written, so G1/G8
        always read a stuck RsN and position_limits.max_daily_loss_rupees behaved as a
        flat per-TRADE ceiling instead of a running per-DAY one -- found when a RsN
        value (meant as a day-level stop) blocked every strategy outright, since even one
        trade's own max loss (RsN-19,000 depending on strategy) exceeded it."""
        if hasattr(crm_ctx, "options_daily_loss_so_far"):
            crm_ctx.options_daily_loss_so_far = max(
                0.0, -self._realized_today_by_mode.get(self._is_paper, 0.0)
            )

    def _crm_precheck(
        self, crm: Any, crm_signal: Any, crm_ctx: Any, lots: int, underlying: str
    ) -> bool:
        """Run every CRM gate except G9 BEFORE asking the LLM: if a deterministic gate
        (daily budget, caps, time, regime...) will refuse anyway, skip the LLM call.
        True = proceed to G9. Doubles without precheck_without_llm always proceed."""
        pre = getattr(crm, "precheck_without_llm", None)
        if pre is None:
            return True
        self._stamp_open_strategies(crm_ctx)
        d = pre(crm_signal, crm_ctx)
        if d.approved and d.final_quantity >= lots:
            return True
        _LOG.info(
            "seller_desk_crm_precheck_blocked underlying=%s strategy=%s gate=%s reason=%s "
            "-- LLM not called",
            underlying,
            crm_signal.strategy_name,
            d.blocking_gate,
            d.blocking_reason,
        )
        return False

    async def _g9_review(
        self,
        crm_signal: Any,
        crm_ctx: CRMContext,
        *,
        underlying: str,
        strategy_type: str,
        regime: str,
        max_loss: float,
        max_profit: float,
        lots: int,
        vix: float | None,
    ) -> bool:
        """G9 LLM confirmation. False = skip this cycle (gate required, no verdict).

        Required when strategies_registry.json `llm_gate_required` is true for this
        strategy (via crm_ctx.llm_gate_required); providers/timeout in
        config/global.json llm.options_g9. Populates meta so the BLOCKING G9 gate
        inside crm.evaluate() can read it. entry_price/stop_loss_pct/target_pct are
        NOT passed to the prompt: build_seller_crm_signal's docstring is explicit
        that those are synthetic CRM-sizing placeholders, not this structure's real
        economics — max_loss/max_profit/lots below are."""
        if not crm_ctx.llm_gate_required.get(registry_name_of(crm_signal), False):
            return True
        from src.llm.providers import g9_chain_timeout, make_options_gate_llm_client

        if not self._g9_llm_loaded:
            self._g9_llm = make_options_gate_llm_client()
            self._g9_llm_loaded = True
        _verdict: dict[str, Any] | None = None
        if self._g9_llm is not None:
            from src.llm.trade_evaluator import evaluate_trade_gated as _evaluate_trade

            # No news_context: run_cycle() isn't given the orchestrator's
            # shared dict (news_recent lives there), unlike the swing/intraday
            # G9 calls — the LLM still reviews on regime/vix/economics alone.
            _verdict = await _evaluate_trade(
                self._g9_llm,
                {
                    "symbol": underlying,
                    "direction": "SELL",
                    "strategy_name": crm_signal.strategy_name,
                    "regime": regime,
                    "max_loss": max_loss,
                    "max_profit": max_profit,
                    "lots": lots,
                    "strategy_health": "HEALTHY",
                    "vix": vix if vix is not None else 15.0,
                },
                self._g9_malformed,
                chain_timeout_secs=g9_chain_timeout("options_g9", 30.0),
            )
            self._g9_malformed = _verdict["malformed"]
            crm_signal.meta["llm_confidence"] = _verdict["llm_confidence"]
            crm_signal.meta["llm_flag"] = _verdict["llm_flag"]
            crm_signal.meta["llm_reason"] = _verdict["llm_reason"]
            crm_signal.meta["llm_evaluated"] = _verdict["evaluated"]
            crm_signal.meta["llm_provider"] = _verdict.get("provider")
            if _verdict["evaluated"]:
                _LOG.info(
                    "options_g9_check underlying=%s strategy=%s flag=%s confidence=%.2f "
                    "provider=%s attempts=%s",
                    underlying,
                    strategy_type,
                    _verdict["llm_flag"],
                    _verdict["llm_confidence"],
                    _verdict.get("provider"),
                    _verdict.get("attempts"),
                )
        if not crm_signal.meta.get("llm_evaluated", False):
            _LOG.warning(
                "seller_desk_g9_no_verdict underlying=%s strategy=%s — LLM gate required, "
                "cycle skipped (%s)",
                underlying,
                strategy_type,
                "no provider configured"
                if self._g9_llm is None
                else str((_verdict or {}).get("llm_reason", "no valid verdict")),
            )
            return False
        return True

    async def _g9_shadow(
        self,
        crm_signal: Any,
        *,
        underlying: str,
        regime: str,
        max_loss: float,
        max_profit: float,
        lots: int,
        vix: float | None,
    ) -> dict[str, Any] | None:
        """NON-blocking LLM verdict for a strategy whose gate is off: same prompt/providers as
        _g9_review, but the verdict is only returned (and logged), never written to the signal's
        llm_* meta, so CRM G9 cannot act on it. Lets paper trades be compared with and without the
        LLM without alternating weeks. None when no provider answered."""
        from src.llm.providers import (  # noqa: PLC0415
            g9_chain_timeout,
            make_options_gate_llm_client,
        )

        if not self._g9_llm_loaded:
            self._g9_llm = make_options_gate_llm_client()
            self._g9_llm_loaded = True
        if self._g9_llm is None:
            return None
        from src.llm.trade_evaluator import evaluate_trade_gated as _evaluate_trade  # noqa: PLC0415

        verdict = await _evaluate_trade(
            self._g9_llm,
            {
                "symbol": underlying,
                "direction": "SELL",
                "strategy_name": crm_signal.strategy_name,
                "regime": regime,
                "max_loss": max_loss,
                "max_profit": max_profit,
                "lots": lots,
                "strategy_health": "HEALTHY",
                "vix": vix if vix is not None else 15.0,
            },
            self._g9_malformed,
            chain_timeout_secs=g9_chain_timeout("options_g9", 30.0),
        )
        self._g9_malformed = verdict["malformed"]
        if not verdict["evaluated"]:
            return None
        out = {
            "flag": verdict["llm_flag"],
            "confidence": verdict["llm_confidence"],
            "reason": verdict["llm_reason"],
            "provider": verdict.get("provider"),
        }
        _LOG.info(
            "options_g9_shadow strategy=%s flag=%s confidence=%.2f provider=%s",
            crm_signal.strategy_name,
            out["flag"],
            float(out["confidence"]),
            out["provider"],
        )
        return out

    async def _execute_and_record(
        self,
        *,
        underlying: str,
        strategy_type: str,
        chain: OptionChain,
        is_paper: bool | None = None,
        **kwargs: Any,
    ) -> OpenPosition | None:
        """Duplicate-proof entry gate in front of ``_place_and_track``. Under one lock (so two
        entries can never interleave) it refuses when a structure with the same (underlying,
        strategy, expiry, mode) is already open -- first in memory, then in the DB, which is the
        truth when memory has drifted. A failed DB check refuses too (fail closed): not knowing
        whether a duplicate exists is never a reason to place one."""
        mode_paper = self._is_paper if is_paper is None else is_paper
        expiry = chain.expiry.date()
        async with self._entry_lock:
            dup = self._open_duplicate_ids(underlying, strategy_type, expiry, mode_paper)
            source = "memory"
            if not dup and self._repo is not None:
                try:
                    dup = await self._repo.open_duplicate_ids(
                        underlying=underlying,
                        strategy_type=strategy_type,
                        expiry=expiry,
                        is_paper=mode_paper,
                    )
                except Exception as exc:  # noqa: BLE001 — fail closed on an unverifiable check
                    _LOG.error(
                        "seller_desk_entry_refused underlying=%s strategy=%s "
                        "reason=duplicate_check_failed err=%s",
                        underlying,
                        strategy_type,
                        exc,
                    )
                    return None
                source = "db"
            if dup:
                _LOG.warning(
                    "seller_desk_entry_refused underlying=%s strategy=%s "
                    "reason=duplicate_open_structure expiry=%s open=%s source=%s",
                    underlying,
                    strategy_type,
                    expiry,
                    dup,
                    source,
                )
                return None
            return await self._place_and_track(
                underlying=underlying,
                strategy_type=strategy_type,
                chain=chain,
                is_paper=is_paper,
                **kwargs,
            )

    async def _place_and_track(
        self,
        *,
        underlying: str,
        strategy_type: str,
        protection_legs: list[OptionLeg],
        income_legs: list[OptionLeg],
        lots: int,
        chain: OptionChain,
        net_premium: float,
        max_loss: float,
        max_profit: float,
        direction: str,
        signal_id: str,
        regime: str,
        today: date,
        now: datetime,
        is_paper: bool | None = None,
        skip_shared_risk: bool = False,
        broker: str | None = None,
    ) -> OpenPosition | None:
        """Place a CRM-approved structure (protection first), record every attempt,
        track + persist the opened position, and notify. Shared by run_cycle and the
        hosted strategies so all use one execution path. `broker` = the strategy's routed
        live broker (None = the primary live broker); ignored for paper."""
        mode_paper = self._is_paper if is_paper is None else is_paper
        executor = self._executor_for(mode_paper, broker)
        exec_broker = None if mode_paper else self._live_broker_of(broker)
        _halt_key = self._equity_key(mode_paper, broker)
        if (
            _halt_key is not None
            and self._entries_halted_keys.get(_halt_key) == today
            # The systematic short premium runs daily at MIN_LOTS (operator decision).
            and strategy_type not in SHORT_PREMIUM_TYPES
        ):
            _LOG.warning(
                "seller_desk_entries_blocked underlying=%s strategy=%s reason="
                "broker_daily_loss_halt key=%s",
                underlying,
                strategy_type,
                _halt_key,
            )
            return None
        if executor is None:
            _LOG.error(
                "seller_desk_no_executor_for_mode underlying=%s strategy=%s mode=%s -- "
                "refusing (that mode's broker is not wired)",
                underlying,
                strategy_type,
                "paper" if mode_paper else "live",
            )
            return None
        try:
            margin_result = await executor.get_order_margin_for_structure(
                protection_legs, income_legs, signal_id
            )
        except Exception as exc:  # noqa: BLE001 — never execute on a fake margin number
            _LOG.error(
                "seller_desk_margin_fetch_failed underlying=%s strategy=%s signal=%s err=%s",
                underlying,
                strategy_type,
                signal_id,
                exc,
            )
            try:
                notify(
                    EventKind.STRATEGY_ERROR,
                    is_paper=mode_paper,
                    symbol=underlying,
                    segment=Segment.OPTIONS,
                    strategy=strategy_type,
                    reason=f"real margin fetch failed: {exc}",
                )
            except Exception:  # notify() must never break the trade path
                pass
            return None
        if margin_result.total_margin <= 0.0 or margin_result.total_margin < max_loss:
            _LOG.error(
                "seller_desk_margin_implausible underlying=%s strategy=%s real=%.0f "
                "theoretical=%.0f -- refusing rather than trusting a parsing bug",
                underlying,
                strategy_type,
                margin_result.total_margin,
                max_loss,
            )
            try:
                notify(
                    EventKind.STRATEGY_ERROR,
                    is_paper=mode_paper,
                    symbol=underlying,
                    segment=Segment.OPTIONS,
                    strategy=strategy_type,
                    reason=(
                        f"implausible real margin {margin_result.total_margin:.0f} < "
                        f"theoretical max_loss {max_loss:.0f} -- treating as a parsing bug"
                    ),
                )
            except Exception:  # notify() must never break the trade path
                pass
            return None
        real_risk_blocked = (
            None
            if skip_shared_risk
            else self.shared_risk_ceiling_reason(
                max_loss, equity_key=self._equity_key(mode_paper, broker)
            )
        )
        if real_risk_blocked is not None:
            _LOG.info(
                "seller_desk_execution_blocked_by_real_margin underlying=%s strategy=%s "
                "reason=%s real_margin=%.0f theoretical_max_loss=%.0f",
                underlying,
                strategy_type,
                real_risk_blocked,
                margin_result.total_margin,
                max_loss,
            )
            return None
        if killed := _kill_switch.entries_blocked(bool(mode_paper), today):
            _LOG.warning(
                "seller_desk_entries_blocked underlying=%s strategy=%s reason=%s",
                underlying,
                strategy_type,
                killed,
            )
            return None
        result = await executor.execute_structure(protection_legs, income_legs, signal_id)
        if self._repo is not None:  # every attempt, including the failed ones, is recorded
            try:
                await self._repo.record_execution(
                    result,
                    protection_legs,
                    income_legs,
                    result.position_id in executor.naked_position_ids(),
                )
            except Exception as exc:  # noqa: BLE001
                _LOG.error(
                    "options_execution_log_write_failed position=%s err=%s", result.position_id, exc
                )
        if (
            strategy_type in SHORT_PREMIUM_TYPES
            or (
                strategy_type == EXPIRY_DAY_TYPE and not protection_legs
            )  # strangle; the fly has wings
        ) and result.outcome == "PARTIAL_DEGRADED":
            # Both legs or nothing: a lone filled short leg is an unplanned directional position.
            stuck = False
            for state in result.protection_legs + result.income_legs:
                if state.filled:
                    try:
                        await executor.close_leg(state.leg, result.position_id)
                        state.filled = False
                    except Exception as exc:  # noqa: BLE001 -- tracked below instead
                        _LOG.critical(
                            "seller_desk_partial_flatten_failed position=%s leg=%s err=%s -- the "
                            "leg stays open and tracked",
                            result.position_id,
                            state.leg.tradingsymbol,
                            exc,
                        )
                        stuck = True
            if not stuck:
                _LOG.error(
                    "options_intraday_short_premium_partial_fill_flattened position=%s -- one leg "
                    "did not fill, the filled leg(s) were closed",
                    result.position_id,
                )
                return None
        if result.outcome not in ("ALL_FILLED", "PARTIAL_DEGRADED"):
            _LOG.warning(
                "seller_desk_execution_failed underlying=%s outcome=%s", underlying, result.outcome
            )
            return None

        if result.outcome == "PARTIAL_DEGRADED":
            # Track only what filled: closing a leg that never did would OPEN a position.
            unfilled = {
                id(st.leg) for st in result.protection_legs + result.income_legs if not st.filled
            }
            protection_legs = [leg for leg in protection_legs if id(leg) not in unfilled]
            income_legs = [leg for leg in income_legs if id(leg) not in unfilled]
            filled_premium = _net_premium(protection_legs, income_legs)
            max_loss += max(0.0, net_premium - filled_premium)  # less credit, more at risk
            net_premium = filled_premium
        position = OpenPosition(
            position_id=result.position_id,
            underlying=underlying,
            strategy_type=strategy_type,
            direction=direction,
            protection_legs=protection_legs,
            income_legs=income_legs,
            entry_premium=net_premium,
            entry_margin=margin_result.total_margin,
            max_loss=max_loss,
            expiry=chain.expiry.date(),
            entered_at=now,
            entry_greeks=_per_lot_greeks(chain, protection_legs, income_legs, lots),
            entry_regime=regime,
            entry_atm_iv=chain.atm_iv(),
            entry_spot=chain.spot,
            entry_short_delta=abs(income_legs[0].delta) if income_legs else None,
            is_paper=mode_paper,
            exec_broker=exec_broker,
        )
        self.positions[position.position_id] = position
        if self._repo is not None:
            try:
                await self._repo.insert_position(
                    position.position_id,
                    underlying=underlying,
                    strategy_type=strategy_type,
                    protection_legs=protection_legs,
                    income_legs=income_legs,
                    expiry=position.expiry,
                    dte_at_entry=compute_dte(position.expiry, today),
                    lot_size_at_entry=chain.lot_size,
                    net_credit=net_premium,
                    max_loss=max_loss,
                    max_profit=max_profit,
                    entry_margin=margin_result.total_margin,
                    entry_greeks=position.entry_greeks,
                    opened_at=now,
                    is_paper=mode_paper,
                    entry_regime=position.entry_regime,
                    entry_atm_iv=position.entry_atm_iv,
                    entry_spot=position.entry_spot,
                    entry_short_delta=position.entry_short_delta,
                    exec_broker=exec_broker,
                )
            except UniqueViolationError:
                # Last-resort layer (migration 088): every earlier duplicate check was bypassed.
                # The orders are already placed -- flatten them (shorts first) and untrack.
                _LOG.error(
                    "seller_desk_duplicate_blocked_by_db_index id=%s underlying=%s strategy=%s "
                    "-- flattening the structure just placed",
                    position.position_id,
                    underlying,
                    strategy_type,
                )
                self.positions.pop(position.position_id, None)
                for state in result.income_legs + result.protection_legs:
                    if state.filled:
                        await executor.close_leg(state.leg, result.position_id)
                return None
            except Exception as exc:  # noqa: BLE001 — persistence is best-effort, never blocks a live position
                _LOG.critical(
                    "seller_desk_position_persist_failed id=%s err=%s", position.position_id, exc
                )
                from src.infrastructure import operator_alerts  # noqa: PLC0415

                operator_alerts.raise_alert(
                    f"Options {position.position_id} {underlying} {strategy_type} is OPEN but was "
                    f"NOT saved to the database ({exc}). It is managed until a restart, then "
                    "lost: note its legs and check the broker.",
                    source=f"options_position_not_saved:{position.position_id}",
                    tier="CRITICAL",
                )
        _LOG.info(
            "seller_desk_position_opened id=%s underlying=%s type=%s lots=%d premium=%.0f",
            position.position_id,
            underlying,
            strategy_type,
            lots,
            net_premium,
        )
        try:
            notify(
                EventKind.ENTRY_FILL,
                is_paper=mode_paper,
                agent_trade_id=position.position_id,
                symbol=underlying,
                segment=Segment.OPTIONS,
                dedupe_key=f"entry:{position.position_id}",
                direction=strategy_type,
                qty=lots,
                fill=net_premium,
                sl=max_loss,
                target=max_profit,
                product=strategy_type,
            )
        except Exception:  # notify() must never fail the trade path
            pass
        return position

    async def run_expiry_day_cycle(
        self,
        underlying: str,
        *,
        today: date,
        now: datetime,
        available_margin: float,
        regime: str,
        vix: float | None,
        crm: CentralRiskManager | None,
        crm_ctx: CRMContext | None,
    ) -> OpenPosition | None:
        """Hypothesis F2 -- NIFTY expiry-day ATM iron butterfly (config options_expiry_day,
        the design notes). Only on the expiry day itself, inside
        the entry window, once per expiry (DB-checked). Paper/live follows the strategy's own
        registry execution_mode. Shares the desk's controls (entry blocks, event blackout,
        caps, risk budget + margin sizing, G9 under its own name, CRM G0-G10, shared
        execution path) with two deliberate exceptions documented in config: the guardian
        lets it hold until exit_by, and the Greeks budget is skipped (defined-risk wings)."""
        cfg = _seller_settings.expiry_day()
        if not cfg.get("enabled", False):
            return None
        if str(cfg.get("structure", "butterfly")) == "strangle":
            return None  # the strangle is entered by the fast loop in short_premium.py, not this 5-minute cycle
        name = str(cfg.get("registry_name", EXPIRY_DAY_TYPE))
        tag = f"expiry_day underlying={underlying}"
        if crm is None or crm_ctx is None:
            _LOG.warning("%s skipped reason=crm_unavailable (fail-closed)", tag)
            return None
        mode_paper = self.strategy_is_paper(name, crm_ctx)
        if not mode_paper and self.live_route_rejection(name, crm_ctx):
            return None
        _route_broker = self.strategy_broker(name, mode_paper, crm_ctx)
        executor = self._executor_for(mode_paper, _route_broker)
        _eq_key = self._equity_key(mode_paper, _route_broker)
        if executor is None:
            _LOG.error(
                "%s skipped reason=mode_not_wired mode=%s -- refusing",
                tag,
                "paper" if mode_paper else "live",
            )
            return None
        start, end = (
            datetime.strptime(x, "%H:%M").time()
            for x in cfg.get("entry_window", ["10:00", "10:20"])
        )
        if not (start <= now.time() <= end):
            return None
        if any(p.strategy_type == EXPIRY_DAY_TYPE for p in self.positions.values()):
            _LOG.info("%s skipped reason=already_open", tag)
            return None
        # earlier: removed the max_strategies_per_index check, same as the condor's
        # earlier fix -- found live earlier (3/3 NIFTY open blocked the fly). It gets
        # one attempt per expiry and already_open above caps it at one concurrent fly, so
        # that is its own slot; CRM G7 exempts it too (_HOSTED_OPTIONS_STRATEGIES).
        blocked_reason = self.entries_blocked_reason(today, available_margin, mode_paper)
        if blocked_reason is not None:
            _LOG.warning("%s skipped reason=entries_blocked detail=%s", tag, blocked_reason)
            return None
        _strat_halted = self.strategy_halted_reason(name, today, mode_paper)
        if _strat_halted is not None:
            _LOG.warning("%s skipped reason=%s", tag, _strat_halted)
            return None
        # fetch_tier1() cannot see today's expiry on expiry day (Kite stamps it 00:00, so the
        # chain builder's `(expiry - now).days >= 0` is false) and hands back next week's --
        # the fly never traded on earlier. Ask for today's expiry explicitly; None means
        # today is not an expiry. Not fixed in the builder: the vol engine/gates rely on it.
        chain = await self._chain_fetcher.fetch_for_expiry(underlying, today)
        if chain is None:
            _LOG.info("%s skipped reason=not_expiry_day (no chain for today's expiry)", tag)
            return None
        # Deliberately not _observe_chain(): expiry-day ATM IV is inflated and would pollute the
        # desk's shared IV/day-reference state.
        expiry = chain.expiry.date()
        if self._repo is not None and await self._repo.has_position_for_expiry(
            strategy_type=EXPIRY_DAY_TYPE, underlying=underlying, expiry=expiry, is_paper=mode_paper
        ):
            _LOG.info("%s skipped reason=already_traded_this_expiry", tag)
            return None
        blackout = await self._event_calendar.selling_blocked(underlying, now)
        if blackout.blocked:
            _LOG.info("%s skipped reason=event_blackout detail=%s", tag, blackout.reason)
            return None

        wing = float(cfg.get("wing_points", 150))
        built = build_expiry_butterfly(chain, 1, wing_points=wing)
        if built is None:
            _LOG.info("%s skipped reason=structure_build_failed (strikes/liquidity)", tag)
            return None
        prot1, inc1 = built
        credit_1lot = _net_premium(prot1, inc1)
        max_loss_1lot = wing * chain.lot_size - credit_1lot
        if credit_1lot <= 0.0 or max_loss_1lot <= 0.0:
            _LOG.info(
                "%s skipped reason=degenerate_economics credit=%.0f max_loss=%.0f",
                tag,
                credit_1lot,
                max_loss_1lot,
            )
            return None
        budget = self._greeks_budget
        if cfg.get("skip_greeks_budget", True):
            # Documented strategy-only exception (config _note): defined-risk, intraday hold.
            budget = GreeksBudget(vega=1e15, delta=1e15, theta=1e15, gamma=1e15)
        try:
            margin_1lot = await executor.get_order_margin_for_structure(
                prot1, inc1, f"{tag}-SIZING"
            )
        except Exception as exc:  # noqa: BLE001 — never size a trade on a fake number if this fails
            _LOG.error("%s skipped reason=margin_fetch_failed detail=%s", tag, exc)
            return None
        if margin_1lot.total_margin <= 0.0 or margin_1lot.total_margin < max_loss_1lot:
            _LOG.error(
                "%s skipped reason=implausible_margin real=%.0f theoretical=%.0f -- refusing "
                "rather than trusting a parsing bug",
                tag,
                margin_1lot.total_margin,
                max_loss_1lot,
            )
            return None
        sizing = size_position(
            self._options_capital,
            self._risk_pct_for(_eq_key),
            max_loss_1lot,
            margin_per_lot=margin_1lot.total_margin,
            available_margin=available_margin,
            current_greeks=self.portfolio_greeks(mode_paper),
            per_lot_greeks=to_rupees(_per_lot_greeks(chain, prot1, inc1, 1), chain.spot),
            greeks_budget=budget,
            margin_safety_pct=self._margin_safety_pct,
        )
        if sizing.rejected or sizing.lots < MIN_LOTS:
            _LOG.info("%s skipped reason=sizing_rejected detail=%s", tag, sizing.reason)
            return None
        lots = min(sizing.lots, int(cfg.get("max_lots", 1)))
        final = build_expiry_butterfly(chain, lots, wing_points=wing)
        if final is None:
            _LOG.info("%s skipped reason=final_structure_build_failed lots=%d", tag, lots)
            return None
        protection_legs, income_legs = final
        net_premium = _net_premium(protection_legs, income_legs)
        max_loss = wing * chain.lot_size * lots - net_premium
        # No shared_risk_ceiling check: the fly has its own slot (one try per expiry, wings
        # cap its loss, sized by the risk budget, closed by exit_by) and must not be starved
        # by the desk's spreads -- found live earlier (open RsN + fly RsN > RsN).
        qty = chain.lot_size * lots
        model_pts = model_credit_points(protection_legs, income_legs, chain.spot, vix, now)
        real_pts = net_premium / qty if qty else 0.0
        _LOG.info(
            "%s candidate expiry=%s mode=%s lots=%d atm=%g wing=%g real_credit_pts=%.1f "
            "model_credit_pts=%s real_vs_model=%s max_loss=%.0f vix=%s",
            tag,
            expiry,
            "paper" if mode_paper else "live",
            lots,
            income_legs[0].strike,
            wing,
            real_pts,
            f"{model_pts:.1f}" if model_pts is not None else "NA",
            f"{real_pts / model_pts:.2f}" if model_pts else "NA",
            max_loss,
            vix,
        )
        signal_id = f"SELLER-{uuid.uuid4().hex[:10].upper()}"
        crm_signal = build_seller_crm_signal(
            signal_id=signal_id,
            underlying=underlying,
            strategy_type=EXPIRY_DAY_TYPE,
            lots=lots,
            max_loss=max_loss,
            max_profit=net_premium,
            regime=regime,
            vix=vix if vix is not None else 15.0,
            registry_name=name,
        )
        crm_signal.strategy_name = name
        if not self._crm_precheck(crm, crm_signal, crm_ctx, lots, underlying):
            return None
        if not await self._g9_review(
            crm_signal,
            crm_ctx,
            underlying=underlying,
            strategy_type=EXPIRY_DAY_TYPE,
            regime=regime,
            max_loss=max_loss,
            max_profit=net_premium,
            lots=lots,
            vix=vix,
        ):
            return None
        self._stamp_open_strategies(crm_ctx)
        decision = crm.evaluate(crm_signal, crm_ctx)
        log_gate_decisions(crm_signal, decision)
        if not decision.approved or decision.final_quantity < lots:
            _LOG.info(
                "%s skipped reason=crm gate=%s detail=%s",
                tag,
                decision.blocking_gate,
                decision.blocking_reason,
            )
            return None
        return await self._execute_and_record(
            underlying=underlying,
            strategy_type=EXPIRY_DAY_TYPE,
            protection_legs=protection_legs,
            income_legs=income_legs,
            lots=lots,
            chain=chain,
            net_premium=net_premium,
            max_loss=max_loss,
            max_profit=net_premium,
            direction="credit",
            signal_id=signal_id,
            regime=regime,
            today=today,
            now=now,
            is_paper=mode_paper,
            skip_shared_risk=True,
            broker=_route_broker,
        )

    def _structure_risk_pct_for(self, name: str, key: str | None) -> float:
        """risk_per_trade_pct of options_capital for registry strategy ``name``: its capital.json
        max_structure_loss_per_strategy_overrides entry of the sizing equity, re-expressed as a % of
        options_capital (as _risk_pct_for does); _risk_pct_for when it has no override."""
        from src.risk.budget import get_budget  # noqa: PLC0415

        opts = get_budget().options
        if name not in dict(opts.max_structure_loss_per_strategy_overrides_pct):
            return self._risk_pct_for(key)
        equity = self._equity_for(key)
        if equity <= 0 or self._options_capital <= 0:
            return 0.0
        return equity * opts.structure_loss_pct_for(name) / self._options_capital

    async def run_weekly_iron_condor_cycle(
        self,
        underlying: str,
        *,
        today: date,
        now: datetime,
        available_margin: float,
        regime: str,
        vix: float | None,
        crm: CentralRiskManager | None,
        crm_ctx: CRMContext | None,
    ) -> OpenPosition | None:
        """Hypothesis AA -- NIFTY weekly positional iron condor (config nifty_weekly_iron_condor,
        the design notes). Only on a weekly expiry day, inside the entry
        window, once per target expiry (DB-checked): short CE/PE nearest spot x (1 +/- short_distance_pct),
        long wings wing_points beyond, in the NEXT weekly expiry, held overnight to it. Sized by capital.json
        max_structure_loss_per_strategy_overrides for its name. Shares the desk's controls (entry blocks,
        event blackout, margin sizing, G9, CRM G0-G10, shared execution path) with two exceptions: its own
        slot outside the desk's shared-risk ceiling (like the expiry fly), and the Greeks budget is skipped
        when skip_greeks_budget (defined-risk wings). Exits: _manage_weekly_iron_condor."""
        cfg = _seller_settings.weekly_iron_condor()
        if not cfg.get("enabled", False):
            return None
        name = str(cfg.get("registry_name", WEEKLY_CONDOR_TYPE))
        tag = f"weekly_condor underlying={underlying}"
        if crm is None or crm_ctx is None:
            _LOG.warning("%s skipped reason=crm_unavailable (fail-closed)", tag)
            return None
        start, end = (
            datetime.strptime(x, "%H:%M").time()
            for x in cfg.get("entry_window", ["15:05", "15:14"])
        )
        if not (start <= now.time() <= end):
            return None
        mode_paper = self.strategy_is_paper(name, crm_ctx)
        if not mode_paper and self.live_route_rejection(name, crm_ctx):
            return None
        _route_broker = self.strategy_broker(name, mode_paper, crm_ctx)
        executor = self._executor_for(mode_paper, _route_broker)
        _eq_key = self._equity_key(mode_paper, _route_broker)
        if executor is None:
            _LOG.error(
                "%s skipped reason=mode_not_wired mode=%s -- refusing",
                tag,
                "paper" if mode_paper else "live",
            )
            return None
        if any(
            p.strategy_type == WEEKLY_CONDOR_TYPE and self._pos_is_paper(p) == mode_paper
            for p in self.positions.values()
        ):
            _LOG.info("%s skipped reason=already_open", tag)
            return None
        blocked_reason = self.entries_blocked_reason(today, available_margin, mode_paper)
        if blocked_reason is not None:
            _LOG.warning("%s skipped reason=entries_blocked detail=%s", tag, blocked_reason)
            return None
        _strat_halted = self.strategy_halted_reason(name, today, mode_paper)
        if _strat_halted is not None:
            _LOG.warning("%s skipped reason=%s", tag, _strat_halted)
            return None
        # Entry day = a weekly expiry: only then does a chain exist for today's own expiry.
        if await self._chain_fetcher.fetch_for_expiry(underlying, today) is None:
            _LOG.info("%s skipped reason=not_expiry_day", tag)
            return None
        # NEXT expiry: the nearest at least 1 calendar day out (today's is stamped 00:00, so it never
        # qualifies after the open). Sanity-bounded to a weekly cycle.
        chain = (await self._chain_fetcher.fetch_tier2(underlying, [1])).get(1)
        if chain is None or not (today < chain.expiry.date() <= today + timedelta(days=10)):
            _LOG.warning(
                "%s skipped reason=next_expiry_unavailable got=%s",
                tag,
                chain.expiry.date() if chain is not None else None,
            )
            return None
        expiry = chain.expiry.date()
        if self._repo is not None and await self._repo.has_position_for_expiry(
            strategy_type=WEEKLY_CONDOR_TYPE,
            underlying=underlying,
            expiry=expiry,
            is_paper=mode_paper,
        ):
            _LOG.info("%s skipped reason=already_traded_this_expiry expiry=%s", tag, expiry)
            return None
        blackout = await self._event_calendar.selling_blocked(underlying, now)
        if blackout.blocked:
            _LOG.info("%s skipped reason=event_blackout detail=%s", tag, blackout.reason)
            return None

        dist = float(cfg.get("short_distance_pct", 2.5))
        wing = float(cfg.get("wing_points", 400))
        stop_mult = float(cfg.get("stop_value_multiple", 4.0))
        built = build_pct_condor(chain, 1, distance_pct=dist, wing_points=wing)
        if built is None:
            _LOG.info("%s skipped reason=structure_build_failed (strikes/liquidity)", tag)
            return None
        prot1, inc1 = built
        if mode_paper:
            _apply_paper_entry_slippage(prot1 + inc1)
        credit_1lot = _net_premium(prot1, inc1)
        max_loss_1lot = wing * chain.lot_size - credit_1lot
        if credit_1lot <= 0.0 or max_loss_1lot <= 0.0:
            _LOG.info(
                "%s skipped reason=degenerate_economics credit=%.0f max_loss=%.0f",
                tag,
                credit_1lot,
                max_loss_1lot,
            )
            return None
        budget = self._greeks_budget
        if cfg.get("skip_greeks_budget", True):
            budget = GreeksBudget(vega=1e15, delta=1e15, theta=1e15, gamma=1e15)
        try:
            margin_1lot = await executor.get_order_margin_for_structure(
                prot1, inc1, f"{tag}-SIZING"
            )
        except Exception as exc:  # noqa: BLE001 — never size a trade on a fake number if this fails
            _LOG.error("%s skipped reason=margin_fetch_failed detail=%s", tag, exc)
            return None
        if margin_1lot.total_margin <= 0.0 or margin_1lot.total_margin < max_loss_1lot:
            _LOG.error(
                "%s skipped reason=implausible_margin real=%.0f theoretical=%.0f -- refusing "
                "rather than trusting a parsing bug",
                tag,
                margin_1lot.total_margin,
                max_loss_1lot,
            )
            return None
        risk_pct = self._structure_risk_pct_for(name, _eq_key)
        sizing = size_position(
            self._options_capital,
            risk_pct,
            max_loss_1lot,
            margin_per_lot=margin_1lot.total_margin,
            available_margin=available_margin,
            current_greeks=self.portfolio_greeks(mode_paper),
            per_lot_greeks=to_rupees(_per_lot_greeks(chain, prot1, inc1, 1), chain.spot),
            greeks_budget=budget,
            margin_safety_pct=self._margin_safety_pct,
        )
        if sizing.rejected or sizing.lots < MIN_LOTS:
            _LOG.info(
                "%s skipped reason=sizing_rejected lots=%d risk_pct_of_options_capital=%.2f "
                "max_loss_1lot=%.0f margin_1lot=%.0f detail=%s",
                tag,
                sizing.lots,
                risk_pct,
                max_loss_1lot,
                margin_1lot.total_margin,
                sizing.reason,
            )
            return None
        lots = min(sizing.lots, int(cfg.get("max_lots", 20)))
        final = build_pct_condor(chain, lots, distance_pct=dist, wing_points=wing)
        if final is None:
            _LOG.info("%s skipped reason=final_structure_build_failed lots=%d", tag, lots)
            return None
        protection_legs, income_legs = final
        gross_credit = _net_premium(protection_legs, income_legs)  # before modelled paper slippage
        if mode_paper:
            _apply_paper_entry_slippage(protection_legs + income_legs)
        net_premium = _net_premium(protection_legs, income_legs)
        max_loss = wing * chain.lot_size * lots - net_premium
        qty = chain.lot_size * lots
        _LOG.info(
            "%s candidate expiry=%s mode=%s lots=%d short_ce=%g short_pe=%g wing=%g spot=%.1f "
            "gross_credit_pts=%.2f booked_credit_pts=%.2f max_loss=%.0f margin_1lot=%.0f stop_cost=%.0f vix=%s",
            tag,
            expiry,
            "paper" if mode_paper else "live",
            lots,
            next(lg.strike for lg in income_legs if lg.instrument_type == "CE"),
            next(lg.strike for lg in income_legs if lg.instrument_type == "PE"),
            wing,
            chain.spot,
            gross_credit / qty if qty else 0.0,
            net_premium / qty if qty else 0.0,
            max_loss,
            margin_1lot.total_margin,
            stop_mult * gross_credit,
            vix,
        )  # fmt: skip
        signal_id = f"SELLER-{uuid.uuid4().hex[:10].upper()}"
        crm_signal = build_seller_crm_signal(
            signal_id=signal_id,
            underlying=underlying,
            strategy_type=WEEKLY_CONDOR_TYPE,
            lots=lots,
            max_loss=max_loss,
            max_profit=net_premium,
            regime=regime,
            vix=vix if vix is not None else 15.0,
            registry_name=name,
        )
        crm_signal.strategy_name = name
        if not self._crm_precheck(crm, crm_signal, crm_ctx, lots, underlying):
            return None
        if not await self._g9_review(
            crm_signal,
            crm_ctx,
            underlying=underlying,
            strategy_type=WEEKLY_CONDOR_TYPE,
            regime=regime,
            max_loss=max_loss,
            max_profit=net_premium,
            lots=lots,
            vix=vix,
        ):
            return None
        self._stamp_open_strategies(crm_ctx)
        decision = crm.evaluate(crm_signal, crm_ctx)
        log_gate_decisions(crm_signal, decision)
        if not decision.approved or decision.final_quantity < lots:
            _LOG.info(
                "%s skipped reason=crm gate=%s detail=%s",
                tag,
                decision.blocking_gate,
                decision.blocking_reason,
            )
            return None
        pos = await self._execute_and_record(
            underlying=underlying,
            strategy_type=WEEKLY_CONDOR_TYPE,
            protection_legs=protection_legs,
            income_legs=income_legs,
            lots=lots,
            chain=chain,
            net_premium=net_premium,
            max_loss=max_loss,
            max_profit=net_premium,
            direction="credit",
            signal_id=signal_id,
            regime=regime,
            today=today,
            now=now,
            is_paper=mode_paper,
            # Own slot like the expiry fly (operator decision): the desk's spreads alone
            # filled the shared ceiling (the shared ceiling was already used up, which would starve a
            # strategy that gets one attempt a week. Its own cap is the structure-loss override.
            skip_shared_risk=True,
            broker=_route_broker,
        )
        if pos is not None:
            # Frozen at entry: the backtest's stop is cost-to-close >= stop_value_multiple x the GROSS
            # credit; designed_max_loss lifts the per-strategy daily-loss cap above the planned worst case.
            meta = {
                "designed_max_loss": max_loss,
                "stop_cost_rupees": stop_mult * gross_credit,
                "stop_value_multiple": stop_mult,
                "gross_credit_rupees": gross_credit,
                "short_distance_pct": dist,
                "wing_points": wing,
            }
            pos.meta.update(meta)
            if self._repo is not None:
                try:
                    await self._repo.set_legs_meta(pos.position_id, meta)
                except Exception as exc:  # noqa: BLE001 -- in-memory meta still drives this process
                    _LOG.error("%s meta_persist_failed id=%s err=%s", tag, pos.position_id, exc)
        return pos

    async def sweep_expiry_guardian(self, today: date, now: datetime) -> None:
        """LAYER0-4 forced closes (options_spec.md §6) — highest priority,
        called before any other sweep in the orchestrator loop ordering. One position's
        failure (e.g. its broker raising) is logged CRITICAL and never stops the others."""
        for position_id, pos in list(self.positions.items()):
            try:
                await self._guardian_one(position_id, pos, today, now)
            except Exception as exc:  # noqa: BLE001 -- isolate; CancelledError still propagates
                _LOG.critical(
                    "seller_desk_guardian_position_failed id=%s err=%r -- continuing with the "
                    "other positions; retried next sweep",
                    position_id,
                    exc,
                )

    async def _guardian_one(
        self, position_id: str, pos: OpenPosition, today: date, now: datetime
    ) -> None:
        d = compute_dte(pos.expiry, today)
        _strangle = is_strangle_position(pos, EXPIRY_DAY_TYPE)
        if pos.strategy_type == EXPIRY_DAY_TYPE and pos.expiry == today and not _strangle:
            # Strategy-only exception (config options_expiry_day): it exists to hold
            # on expiry day, so the guardian takes over only from exit_by onward.
            exit_by = datetime.strptime(
                str(_seller_settings.expiry_day().get("exit_by", "14:45")), "%H:%M"
            ).time()
            if now.time() < exit_by:
                return
        if pos.strategy_type == WEEKLY_CONDOR_TYPE:
            # Strategy-only exception (config nifty_weekly_iron_condor): a positional condor held to its
            # expiry. No DTE<=3 close; on expiry day _manage_weekly_iron_condor exits at exit_by and the
            # guardian takes over only from then, as the backstop.
            if pos.expiry > today:
                return
            exit_by = datetime.strptime(
                str(_seller_settings.weekly_iron_condor().get("exit_by", "15:00")), "%H:%M"
            ).time()
            if pos.expiry == today and now.time() < exit_by:
                return
        if pos.strategy_type in SHORT_PREMIUM_TYPES or _strangle or pos.strategy_type == BUYER_TYPE:
            # Intraday by design: the strategy's own loop exits at its exit_time; the guardian
            # only takes over from there as the backstop (a stale prior-day row falls through).
            exit_str = str(pos.meta.get("exit_time") or "15:01")
            if (
                pos.entered_at.astimezone(_IST).date() == today
                and now.time() < datetime.strptime(exit_str, "%H:%M").time()
            ):
                return
        action = guardian_evaluate(d, now.time(), is_expiry_day=(pos.expiry == today))
        if action.close_now:
            await self._close_position(position_id, reason=action.reason)

    async def _track_desk_book_levels(self, current_prices: dict[str, float]) -> None:
        """Desk BOOK level tracker (src/options/desk_book_levels.py, record only): per mode, the open P&L of the
        carry positions vs levels of their combined max profit -> DB options_desk_book_levels. A mode with an
        unpriced leg is skipped (a blind mark never records); never raises into the sweep."""
        try:
            levels = _desk_levels.parse_levels(_seller_settings.desk_book_levels())
            if not levels or self._repo is None:
                return
            store: dict[str, dict[str, Any]] | None = self.__dict__.get("_desk_book_levels")
            if store is None:
                store = await self._repo.load_desk_book_levels()
                self.__dict__["_desk_book_levels"] = store
            now = datetime.now(_IST)
            for is_paper, book in ((True, "paper"), (False, "live")):
                mine = [
                    (pid, p)
                    for pid, p in self.positions.items()
                    if self._pos_is_paper(p) == is_paper and not is_same_day_position(p)
                ]
                if any(
                    leg.tradingsymbol not in current_prices
                    for _, p in mine
                    for leg in p.protection_legs + p.income_legs
                ):
                    continue
                st = store.setdefault(book, {})
                if not mine and not st.get("ids"):
                    continue
                mtm = sum(self._unrealized_pnl(p, current_prices) for _, p in mine)
                max_profit = sum(abs(float(p.entry_premium or 0.0)) for _, p in mine)
                if _desk_levels.step(st, [pid for pid, _ in mine], mtm, max_profit, now, levels):
                    _LOG.info(
                        "desk_book_levels book=%s open=%d mtm=%.0f max_profit=%.0f peak=%.0f touches=%s",
                        book,
                        len(mine),
                        mtm,
                        max_profit,
                        st["peak"],
                        st["touches"],
                    )
                await self._repo.save_desk_book_levels(book, st)
        except Exception as exc:  # noqa: BLE001 -- display/record only; the sweep must go on
            _LOG.warning("desk_book_levels_failed err=%s", exc)

    async def _giveback_shadow(
        self, position_id: str, pos: OpenPosition, unrealized: float, prices: dict[str, float]
    ) -> None:
        """Multi-day giveback SHADOW (src/options/giveback_shadow.py): records rule touches in the position's
        legs meta. Never closes, never sends an order; a failure never touches position management."""
        try:
            rules = _giveback.parse_rules(_seller_settings.giveback_shadow_multiday())
            touches = _giveback.evaluate(pos, unrealized, prices, datetime.now(_IST), rules)
            if not touches:
                return
            merged = {**(pos.meta.get(_giveback.META_KEY) or {}), **touches}
            pos.meta[_giveback.META_KEY] = merged
            for key, t in touches.items():
                _LOG.info(
                    "giveback_shadow_touched id=%s rule=%s peak=%.0f pnl=%.0f exit_cost_est=%.0f",
                    position_id, key, t["peak"], t["pnl"], t["exit_cost_est"],
                )  # fmt: skip
            if self._repo is not None:
                await self._repo.set_legs_meta(position_id, {_giveback.META_KEY: merged})
        except Exception as exc:  # noqa: BLE001 -- research data only
            _LOG.warning("giveback_shadow_failed id=%s err=%s", position_id, exc)

    async def _operator_close_one(self, position_id: str) -> None:
        """One operator close, isolated: a raise is logged CRITICAL once per id per process and
        the id is not retried for _OPERATOR_CLOSE_RETRY_SECONDS; the other ids and the rest of
        the sweep always run. CancelledError/KeyboardInterrupt are not Exceptions: they propagate."""
        last = self._operator_close_failed_at.get(position_id)
        if last is not None and _monotonic() - last < _OPERATOR_CLOSE_RETRY_SECONDS:
            return
        _LOG.warning("seller_desk_operator_close id=%s reason=OPERATOR_CLOSE", position_id)
        try:
            await self._close_position(position_id, reason="OPERATOR_CLOSE")
        except Exception as exc:  # noqa: BLE001 -- isolate; never abort the whole sweep
            self._operator_close_failed_at[position_id] = _monotonic()
            if position_id in self._operator_close_failure_logged:
                _LOG.warning(
                    "seller_desk_operator_close_failed_again id=%s err=%r", position_id, exc
                )
            else:
                self._operator_close_failure_logged.add(position_id)
                _LOG.critical(
                    "seller_desk_operator_close_failed id=%s err=%r -- position kept; retried "
                    "at most once every %ds; check it at the broker",
                    position_id,
                    exc,
                    _OPERATOR_CLOSE_RETRY_SECONDS,
                )
            return
        self._operator_close_failed_at.pop(position_id, None)

    async def sweep_position_manager(
        self,
        *,
        today: date,
        blackout_active: bool,
        current_prices: dict[str, float],
        current_ivs: dict[str, float],
        chains: dict[str, OptionChain] | None = None,
    ) -> None:
        """Profit/stop/delta-breach/IV-crush checks (options_spec.md §10), plus
        the §10 adjustment engine (roll the untested income leg) when a delta
        breach fires and ``adjustments.execute_rolls`` is on
        (config/options_settings.json — off by default; when off, a breach is
        only logged, matching every other behavior exactly as before this
        method could execute a roll).

        ``chains`` maps ``pos.underlying`` (e.g. "NSE:NIFTY") to that
        underlying's current OptionChain — required to find a new strike and
        its bid/ask when a roll executes; a position whose underlying has no
        chain this cycle just skips the roll attempt (logged), not a crash.

        Entry/current IV comparison is not wired (0.0/0.0 → IV-crush check
        never fires) — this build doesn't persist per-position entry IV
        anywhere yet (see module docstring on in-memory state); documented
        gap, not a silent no-op presented as complete.
        """
        chains = chains or {}
        self._last_marks = dict(current_prices)
        # Operator-requested closes first (config `operator_actions.close_position_ids`, read
        # fresh each sweep). Audited, one-shot per id: once closed it is no longer in
        # self.positions, so a leftover id in the file is inert.
        for _op_id in _seller_settings.operator_close_position_ids():
            if _op_id in self.positions or _op_id in self.held_positions:
                await self._operator_close_one(_op_id)
        await self._resolve_held_positions()
        for _u, _c in chains.items():
            self._observe_chain(_u, _c, today)
        await self._track_desk_book_levels(current_prices)
        expiry_chains: dict[tuple[str, date], OptionChain | None] = {}
        for position_id, pos in list(self.positions.items()):
            unrealized = self._unrealized_pnl(pos, current_prices)
            missing = [
                leg.tradingsymbol
                for leg in pos.protection_legs + pos.income_legs
                if leg.tradingsymbol not in current_prices
            ]
            if missing:
                # _unrealized_pnl falls back to the ENTRY premium for an unpriced leg, i.e.
                # that leg's move reads as zero -- stop/target are blind to it. Say so.
                _LOG.warning(
                    "seller_desk_pnl_price_missing id=%s legs=%s -- P&L uses entry premium "
                    "for these legs, stop/target cannot see their move",
                    position_id,
                    missing,
                )
            elif pos.peak_unrealized_pnl is None or unrealized > pos.peak_unrealized_pnl:
                pos.peak_unrealized_pnl = unrealized
                if unrealized > 0.0 and self._repo is not None:
                    try:
                        await self._repo.update_peak_unrealized(position_id, unrealized)
                    except Exception as exc:  # noqa: BLE001 — best-effort, in-memory value still holds
                        _LOG.warning(
                            "seller_desk_peak_persist_failed id=%s err=%s", position_id, exc
                        )
            if (
                pos.strategy_type in SHORT_PREMIUM_TYPES
                or pos.strategy_type
                == BUYER_TYPE  # own 10 s loop: Supertrend flip + time exit, nothing else
                or is_strangle_position(pos, EXPIRY_DAY_TYPE)
            ):
                # Per-leg SL + time exit live in src/options/short_premium.py (own 10s loop; this
                # 5-minute sweep is far too coarse for a 23% leg stop). No rolls, ever.
                continue
            if pos.strategy_type == EXPIRY_DAY_TYPE:
                await self._manage_expiry_day(position_id, pos, unrealized, today, missing)
                continue
            if pos.strategy_type == WEEKLY_CONDOR_TYPE:
                await self._manage_weekly_iron_condor(
                    position_id, pos, current_prices, today, missing, datetime.now(_IST)
                )
                continue
            if (
                not missing
            ):  # multi-day positions only (the two `continue`s above); a blind mark never records
                await self._giveback_shadow(position_id, pos, unrealized, current_prices)
            # OptionLeg.delta is set once at entry and never touched again --
            # without this refresh, check_delta_breach_any_leg keeps comparing
            # against the entry-time delta forever, so a breach can never fire
            # no matter how far the underlying has actually moved (found
            # earlier: a 10-day-old NIFTY bull_put_spread whose short strike
            # went from -0.26 delta to near-ATM never logged a single breach).
            # The chain must be the position's OWN expiry: `chains` holds only the nearest
            # expiry, and a strike-only match against it reads another expiry's delta
            # (found earlier: an an earlier day spread refreshed from the an earlier day chain).
            leg_chain = await self._chain_for_position(pos, chains, expiry_chains)
            if leg_chain is None:
                _LOG.warning(
                    "seller_desk_no_chain_for_position id=%s underlying=%s expiry=%s -- leg "
                    "deltas not refreshed, rolls unavailable this cycle",
                    position_id,
                    pos.underlying,
                    pos.expiry,
                )
            else:
                by_strike = {row.strike: row for row in leg_chain.strikes}
                for leg in pos.income_legs:
                    row = by_strike.get(leg.strike)
                    current_delta = (
                        (row.call_delta if leg.instrument_type == "CE" else row.put_delta)
                        if row is not None
                        else None
                    )
                    if current_delta is not None:
                        leg.delta = current_delta
                    else:
                        _LOG.warning(
                            "seller_desk_leg_delta_stale id=%s leg=%s -- no live delta in the chain, "
                            "breach check is using the ENTRY delta %.2f",
                            position_id,
                            leg.tradingsymbol,
                            leg.delta,
                        )
            # Delta breach protects a CREDIT structure's short strike. In a debit spread the
            # short leg is the hedge and its delta rising means the spread is winning; the
            # risk there is the long leg decaying, which the debit stop / breakeven lock
            # cover. Applying the credit rule would close a winner as a "breach".
            breach = (
                check_delta_breach_any_leg(
                    pos.income_legs,
                    blackout_active=blackout_active,
                    # a bull_put/bear_call vertical (one short leg, nothing to roll) has its own
                    # threshold; keyed on the structure, NOT leg count -- a condor reduced to one
                    # leg by a per-leg close is naked-ish and keeps the condor rule.
                    threshold=(
                        single_sided_tested_delta(blackout_active=blackout_active)
                        if pos.strategy_type in _SINGLE_SIDED_TYPES and len(pos.income_legs) == 1
                        else None
                    ),
                )
                if pos.direction == "credit"
                else ManagementAction("NONE", "delta breach not applicable to debit")
            )
            if breach.action == "ADJUST":
                self._breach_streak[position_id] = self._breach_streak.get(position_id, 0) + 1
            else:
                self._breach_streak.pop(position_id, None)
            if breach.action == "ADJUST" and not pos.was_breached:
                pos.was_breached = True
                if self._repo is not None:
                    try:
                        await self._repo.mark_breached(position_id)
                    except Exception as exc:  # noqa: BLE001 — best-effort flag
                        _LOG.warning(
                            "seller_desk_mark_breached_failed id=%s err=%s", position_id, exc
                        )
            actions = pm_evaluate_position(
                direction=pos.direction,
                short_strike_delta=None,  # breach already checked above (multi-leg)
                unrealized_pnl=unrealized,
                # Max profit of a credit spread is the credit received. entry_margin is the
                # max LOSS, so a 50% target of it exceeded the credit and never fired.
                max_potential=abs(pos.entry_premium),
                premium=abs(pos.entry_premium),
                dte=compute_dte(pos.expiry, today),
                entry_iv=0.0,
                current_iv=0.0,
                blackout_active=blackout_active,
                peak_unrealized_pnl=pos.peak_unrealized_pnl,
            )
            # One line per open position per sweep: silence used to be indistinguishable
            # from "checked, nothing to do" (four "no adjustments" reports, 2026-09).
            _premium = abs(pos.entry_premium)
            _LOG.info(
                "seller_desk_position_check id=%s underlying=%s type=%s dir=%s dte=%d "
                "unrealized=%.0f pct_of_premium=%.0f peak=%s chain_expiry=%s breach=%s "
                "triggered=%s legs=%s",
                position_id,
                pos.underlying,
                pos.strategy_type,
                pos.direction,
                compute_dte(pos.expiry, today),
                unrealized,
                (unrealized / _premium * 100.0) if _premium > 0.0 else 0.0,
                f"{pos.peak_unrealized_pnl:.0f}" if pos.peak_unrealized_pnl is not None else None,
                leg_chain.expiry.date() if leg_chain is not None else None,
                breach.action,
                [a.reason for a in actions if a.action != "NONE"] or None,
                [
                    f"{leg.tradingsymbol}:{leg.direction[0]}:{leg.premium:g}->"
                    f"{current_prices.get(leg.tradingsymbol, 'NA')}(d={leg.delta:.2f})"
                    for leg in pos.protection_legs + pos.income_legs
                ],
            )
            if any(a.action == "CLOSE" for a in actions):
                reasons = ", ".join(a.reason for a in actions if a.action == "CLOSE")
                await self._close_isolated(position_id, reason=reasons)
                continue
            if breach.action != "ADJUST":
                continue
            _LOG.warning(
                "seller_desk_delta_breach id=%s underlying=%s side=%s reason=%s",
                position_id,
                pos.underlying,
                breach.breached_instrument_type,
                breach.reason,
            )
            if _seller_settings.adjustment_settings().get("execute_rolls", False):
                await self._attempt_adjustment(
                    position_id, pos, breach, leg_chain, today, unrealized
                )

    def open_leg_symbols(self) -> list[str]:
        """Every leg symbol of every open desk position (what the fast exit loop prices)."""
        return [
            leg.tradingsymbol
            for pos in self.positions.values()
            for leg in pos.protection_legs + pos.income_legs
        ]

    async def sweep_fast_exits(
        self, *, today: date, current_prices: dict[str, float]
    ) -> list[str]:
        """Price-only exits (profit target, stop loss, breakeven lock, DTE) for the multi-day desk
        positions, meant to run every few seconds on websocket prices.

        ``sweep_position_manager`` (5 minutes) evaluates the same rules but also needs the option chain
        for delta-breach/rolls, so a target touched between two sweeps used to be missed. This runs ONLY
        the price rules, with the same inputs and the same ``evaluate_position`` call, so it never
        decides differently from the slow sweep, only sooner. Delta breach, rolls, expiry-day, weekly
        condor and the short-premium/buyer types stay with their own loops. A position with any
        unpriced leg is skipped (a blind mark never decides). Returns the ids it closed.
        """
        closed: list[str] = []
        for position_id, pos in list(self.positions.items()):
            if (
                pos.strategy_type in SHORT_PREMIUM_TYPES
                or pos.strategy_type == BUYER_TYPE
                or is_strangle_position(pos, EXPIRY_DAY_TYPE)
                or pos.strategy_type in (EXPIRY_DAY_TYPE, WEEKLY_CONDOR_TYPE)
            ):
                continue
            if any(
                leg.tradingsymbol not in current_prices
                for leg in pos.protection_legs + pos.income_legs
            ):
                continue
            unrealized = self._unrealized_pnl(pos, current_prices)
            if pos.peak_unrealized_pnl is None or unrealized > pos.peak_unrealized_pnl:
                pos.peak_unrealized_pnl = unrealized
                if unrealized > 0.0 and self._repo is not None:
                    try:
                        await self._repo.update_peak_unrealized(position_id, unrealized)
                    except Exception as exc:  # noqa: BLE001 — best-effort, in-memory value still holds
                        _LOG.warning(
                            "seller_desk_peak_persist_failed id=%s err=%s", position_id, exc
                        )
            actions = pm_evaluate_position(
                direction=pos.direction,
                short_strike_delta=None,
                unrealized_pnl=unrealized,
                max_potential=abs(pos.entry_premium),
                premium=abs(pos.entry_premium),
                dte=compute_dte(pos.expiry, today),
                entry_iv=0.0,
                current_iv=0.0,
                blackout_active=False,
                peak_unrealized_pnl=pos.peak_unrealized_pnl,
            )
            close_reasons = [a.reason for a in actions if a.action == "CLOSE"]
            if not close_reasons:
                continue
            reason = ", ".join(close_reasons)
            _LOG.warning(
                "seller_desk_fast_exit id=%s unrealized=%.0f reason=%s", position_id, unrealized, reason
            )
            await self._close_isolated(position_id, reason=reason)
            if position_id not in self.positions:
                closed.append(position_id)
        return closed

    async def _manage_expiry_day(
        self,
        position_id: str,
        pos: OpenPosition,
        unrealized: float,
        today: date,
        missing_legs: list[str],
    ) -> None:
        """Hypothesis F2 exits: TP at profit_target_pct of the credit, SL when the loss
        reaches stop_loss_credit_multiple x credit, and a hard time exit at exit_by (the
        guardian also closes from exit_by). TP/SL skip a cycle with an unpriced leg; the
        time exit never does."""
        cfg = _seller_settings.expiry_day()
        credit = abs(pos.entry_premium)
        tp = float(cfg.get("profit_target_pct", 50)) / 100.0 * credit
        sl = float(cfg.get("stop_loss_credit_multiple", 2.0)) * credit
        exit_by = datetime.strptime(str(cfg.get("exit_by", "14:45")), "%H:%M").time()
        now_t = datetime.now(_IST).time()
        reason: str | None = None
        if pos.expiry <= today and now_t >= exit_by:
            reason = f"EXPIRY_DAY_TIME_EXIT {exit_by:%H:%M}"
        elif not missing_legs and credit > 0.0:
            if unrealized >= tp:
                reason = f"EXPIRY_DAY_TP pnl={unrealized:.0f} >= {tp:.0f}"
            elif unrealized <= -sl:
                reason = f"EXPIRY_DAY_SL pnl={unrealized:.0f} <= -{sl:.0f}"
        _LOG.info(
            "seller_desk_position_check id=%s underlying=%s type=%s mode=%s unrealized=%.0f "
            "pct_of_premium=%.0f tp=%.0f sl=-%.0f missing_legs=%s triggered=%s",
            position_id,
            pos.underlying,
            pos.strategy_type,
            "paper" if self._pos_is_paper(pos) else "live",
            unrealized,
            (unrealized / credit * 100.0) if credit > 0.0 else 0.0,
            tp,
            sl,
            missing_legs or None,
            reason,
        )
        if reason is not None:
            await self._close_isolated(position_id, reason=reason)

    async def _manage_weekly_iron_condor(
        self,
        position_id: str,
        pos: OpenPosition,
        current_prices: dict[str, float],
        today: date,
        missing_legs: list[str],
        now: datetime,
    ) -> None:
        """Hypothesis AA exits. Expiry day: close at exit_by (the guardian is only the backstop after
        it). Every other day, ONCE inside stop_check_window: close when cost-to-close >= meta
        stop_cost_rupees (stop_value_multiple x gross entry credit) -- the backtest's daily-close stop.
        No take-profit, no rolls. An unpriced leg skips the check (logged) and it is retried on the
        next sweep inside the window."""
        cfg = _seller_settings.weekly_iron_condor()
        now_t = now.time()
        exit_by = datetime.strptime(str(cfg.get("exit_by", "15:00")), "%H:%M").time()
        w0, w1 = (
            datetime.strptime(x, "%H:%M").time()
            for x in cfg.get("stop_check_window", ["15:15", "15:25"])
        )
        if pos.expiry <= today:
            if now_t >= exit_by:
                await self._close_weekly_condor(
                    position_id, pos, current_prices,
                    reason=f"WEEKLY_CONDOR_EXPIRY_EXIT {exit_by:%H:%M}", stop=False,
                )  # fmt: skip
            return
        if not (w0 <= now_t <= w1) or pos.meta.get("stop_checked_on") == today.isoformat():
            return
        if missing_legs:
            _LOG.warning(
                "weekly_condor_stop_check_skipped id=%s reason=unpriced_legs legs=%s -- retried next sweep",
                position_id,
                missing_legs,
            )
            return
        cost = sum(
            (1.0 if leg.direction == "SELL" else -1.0)
            * current_prices[leg.tradingsymbol]
            * leg.quantity
            for leg in pos.income_legs + pos.protection_legs
        )
        stop_cost = float(pos.meta.get("stop_cost_rupees") or 0.0)
        triggered = stop_cost > 0.0 and cost >= stop_cost
        if not triggered:  # a failed stop close is checked (and retried) again next sweep
            pos.meta["stop_checked_on"] = today.isoformat()
        _LOG.info(
            "weekly_condor_stop_check id=%s mode=%s dte=%d cost_to_close=%.0f stop_cost=%.0f "
            "booked_credit=%.0f triggered=%s",
            position_id,
            "paper" if self._pos_is_paper(pos) else "live",
            compute_dte(pos.expiry, today),
            cost,
            stop_cost,
            abs(pos.entry_premium),
            triggered,
        )
        if self._repo is not None and not triggered:
            try:
                await self._repo.set_legs_meta(position_id, {"stop_checked_on": today.isoformat()})
            except Exception as exc:  # noqa: BLE001 -- in-memory flag still holds this process
                _LOG.warning("weekly_condor_meta_persist_failed id=%s err=%s", position_id, exc)
        if triggered:
            await self._close_weekly_condor(
                position_id, pos, current_prices,
                reason=f"WEEKLY_CONDOR_STOP cost={cost:.0f} >= {stop_cost:.0f}", stop=True,
            )  # fmt: skip

    async def _close_weekly_condor(
        self,
        position_id: str,
        pos: OpenPosition,
        current_prices: dict[str, float],
        *,
        reason: str,
        stop: bool,
    ) -> None:
        """Close the whole condor. Paper: every leg fills at the price the decision saw PLUS modelled
        slippage (paper_slippage; doubled for a stop), never at the LTP itself."""
        if self._pos_is_paper(pos):
            executor = self._executor_for_position(pos)
            hint = getattr(executor, "hint_prices", None) if executor is not None else None
            if callable(hint):
                hint(
                    {
                        leg.tradingsymbol: paper_close_price(
                            current_prices[leg.tradingsymbol], leg.direction, stop=stop
                        )
                        for leg in pos.income_legs + pos.protection_legs
                        if leg.tradingsymbol in current_prices
                    }
                )
        await self._close_isolated(position_id, reason=reason)

    def _open_duplicate_ids(
        self, underlying: str, strategy_type: str, expiry: date, mode_paper: bool
    ) -> list[str]:
        """Ids of open in-memory positions with the same (underlying, strategy_type, expiry,
        mode). One structure per key, whatever the count caps say -- two identical spreads are
        the same bet doubled, never a diversification."""
        return [
            pid
            for pid, p in self.positions.items()
            if p.underlying == underlying
            and p.strategy_type == strategy_type
            and p.expiry == expiry
            and self._pos_is_paper(p) == mode_paper
        ]

    def _same_direction_open(self, strategy_type: str) -> list[str]:
        """Ids of open positions on the same directional side as ``strategy_type`` when that
        already meets ``position_limits.max_same_direction_strategies`` (default 1; 0 turns the
        guard off); empty when the candidate may proceed. Non-directional structures
        (condors, butterflies, straddles) are never blocked here."""
        side = _DIRECTIONAL_SIDE.get(strategy_type)
        limit = _seller_settings.max_same_direction_strategies()
        if side is None or limit <= 0:
            return []
        open_ids = [
            pid
            for pid, p in self.positions.items()
            if _DIRECTIONAL_SIDE.get(p.strategy_type) == side
            and self._pos_is_paper(p) == self._is_paper  # desk-own entries: per mode
        ]
        return open_ids if len(open_ids) >= limit else []

    async def _chain_for_position(
        self,
        pos: OpenPosition,
        chains: dict[str, OptionChain],
        cache: dict[tuple[str, date], OptionChain | None],
    ) -> OptionChain | None:
        """The chain for ``pos``'s own expiry: the already-fetched nearest-expiry chain if
        that is the same expiry, else one fetch per (underlying, expiry) per sweep. ``None``
        when unavailable -- never a chain of a different expiry."""
        near = chains.get(pos.underlying)
        if near is not None:
            near_expiry = near.expiry.date() if isinstance(near.expiry, datetime) else near.expiry
            if near_expiry == pos.expiry:
                return near
        key = (pos.underlying, pos.expiry)
        if key not in cache:
            try:
                cache[key] = await self._chain_fetcher.fetch_for_expiry(pos.underlying, pos.expiry)
            except Exception as exc:  # noqa: BLE001 — one failed fetch must not stop the sweep
                _LOG.warning(
                    "seller_desk_expiry_chain_fetch_failed underlying=%s expiry=%s err=%s",
                    pos.underlying,
                    pos.expiry,
                    exc,
                )
                cache[key] = None
        return cache[key]

    async def _attempt_adjustment(
        self,
        position_id: str,
        pos: OpenPosition,
        breach: ManagementAction,
        chain: OptionChain | None,
        today: date,
        unrealized_pnl: float,
    ) -> None:
        """Executes options_spec.md §10's adjustment: cost-benefit gate first
        (adjustment_engine.evaluate_adjustment), then roll the untested
        income leg toward price (find_strike_by_delta at the structure's own
        original target delta) or close the position if the gate says the
        cure is worse than the disease. Only reachable when
        adjustments.execute_rolls is on -- see sweep_position_manager.

        Single-sided credit verticals (bull_put_spread/bear_call_spread) have
        only one income leg -- there is no untested side to roll, and unlike
        an Iron Condor a roll here has no safe-side premium funding it (it
        just re-underwrites the same directional bet at a worse cost basis).
        The spec's roll mechanism is Iron-Condor-specific (§10 example);
        for a single-leg structure a delta breach is treated as a close
        signal instead of silently skipping (found earlier -- a breached
        bull_put_spread logged the breach every cycle but never acted)."""
        if len(pos.income_legs) < 2:
            await self._close_isolated(
                position_id,
                reason=f"DELTA_BREACH_CLOSE single-sided spread, nothing to roll: {breach.reason}",
            )
            return
        untested_leg = next(
            (
                leg
                for leg in pos.income_legs
                if leg.instrument_type != breach.breached_instrument_type
            ),
            None,
        )
        if untested_leg is None or chain is None:
            _LOG.warning(
                "seller_desk_adjustment_skipped id=%s reason=%s",
                position_id,
                "no_untested_leg" if untested_leg is None else "no_chain_for_underlying",
            )
            return

        new_row = find_strike_by_delta(chain, target_short_delta(), untested_leg.instrument_type)
        if new_row is None or new_row.strike == untested_leg.strike:
            _LOG.warning(
                "seller_desk_adjustment_skipped id=%s reason=no_candidate_strike", position_id
            )
            return
        new_leg = leg_from_chain_row(
            new_row, untested_leg.instrument_type, "SELL", untested_leg.lots, untested_leg.lot_size
        )
        old_row = next((r for r in chain.strikes if r.strike == untested_leg.strike), None)
        old_quote = (
            (old_row.call if untested_leg.instrument_type == "CE" else old_row.put)
            if old_row is not None
            else None
        )
        new_quote = new_row.call if untested_leg.instrument_type == "CE" else new_row.put
        if new_leg is None or old_quote is None or new_quote is None:
            _LOG.warning("seller_desk_adjustment_skipped id=%s reason=no_quote", position_id)
            return

        # Cost-benefit uses the 2 legs actually touched (1 close + 1 open) --
        # the spec's "4 legs" line reads like boilerplate for a full-structure
        # rebuild and contradicts its own single-side worked example.
        notional = untested_leg.strike * untested_leg.quantity
        cost = estimate_adjustment_cost(
            [(old_quote.bid, old_quote.ask), (new_quote.bid, new_quote.ask)], notional
        )
        # Spec: "current_credit_value - already_captured_profit". This build has
        # no separate mark-to-market credit-value feed, so already-realized
        # gain is used as the proxy -- documented approximation, not spec-exact.
        remaining_premium = max(0.0, abs(pos.entry_premium) - max(0.0, unrealized_pnl))

        decision = evaluate_adjustment(
            dte=compute_dte(pos.expiry, today),
            adjustments_so_far=pos.adjustments_made,
            adjustment_cost=cost,
            remaining_premium=remaining_premium,
        )
        if decision.action == "CLOSE":
            await self._close_isolated(position_id, reason=decision.reason)
            return

        roll_exec = self._executor_for_position(pos)
        if roll_exec is None:
            return  # logged CRITICAL; never rolled through another mode's or broker's account
        try:
            rolled = await roll_exec.roll_leg(untested_leg, new_leg, position_id)
        except Exception as exc:  # noqa: BLE001 -- old leg not closed; retried next sweep
            _LOG.error("seller_desk_adjustment_roll_failed id=%s err=%s", position_id, exc)
            return
        exits = getattr(roll_exec, "roll_exits", None)
        if isinstance(exits, dict) and untested_leg.tradingsymbol in exits:
            price = exits.pop(untested_leg.tradingsymbol)
            await self._record_leg_exit(
                pos,
                untested_leg,
                float(price if price is not None else untested_leg.premium),
                now=datetime.now(_IST),
                reason="ROLL",
                trigger=None,
                estimated=price is None,
            )
        if rolled is None:
            _LOG.warning("seller_desk_adjustment_roll_failed id=%s", position_id)
            return
        if untested_leg in pos.income_legs:
            pos.income_legs = [rolled if leg is untested_leg else leg for leg in pos.income_legs]
        else:
            pos.income_legs = [*pos.income_legs, rolled]
        pos.adjustments_made += 1
        _LOG.warning(
            "seller_desk_adjustment_executed id=%s old_strike=%.0f new_strike=%.0f "
            "adjustments_made=%d",
            position_id,
            untested_leg.strike,
            rolled.strike,
            pos.adjustments_made,
        )
        if self._repo is not None:
            try:
                await self._repo.record_adjustment(
                    position_id,
                    protection_legs=pos.protection_legs,
                    income_legs=pos.income_legs,
                    old_leg=untested_leg,
                    new_leg=rolled,
                    adjustment_cost=cost,
                    remaining_premium=remaining_premium,
                    reason=decision.reason,
                    adjustments_made=pos.adjustments_made,
                    adjusted_at=datetime.now(_IST),
                )
            except Exception as exc:  # noqa: BLE001 — persistence is best-effort, never blocks a live roll
                _LOG.warning("seller_desk_adjustment_persist_failed id=%s err=%s", position_id, exc)

    async def sweep_margin_monitor(self, current_margins: dict[str, float]) -> None:
        """Margin-shock detection (options_spec.md §11)."""
        for position_id, pos in list(self.positions.items()):
            current = current_margins.get(position_id)
            if current is None:
                continue
            alert = evaluate_position_margin(pos.entry_margin, current)
            if alert.level == "CRITICAL":
                await self._close_isolated(position_id, reason=alert.reason)

    async def _run_autopsy(self, pos: OpenPosition, realized_pnl: float | None) -> None:
        """Post-close autopsy (options_spec.md 18): run every question we have inputs for
        and store the findings in options_learning_log. Best-effort -- never blocks or
        fails a close. Counterfactual questions (hold-to-expiry, no-adjustment) are
        unknowable at close time and are skipped, not guessed."""
        try:
            last_regime = self._last_regime.get(pos.underlying)
            spot_now = self._spot.get(pos.underlying)
            iv_now = self._atm_iv.get(pos.underlying)
            iv_change_pct = (
                (iv_now - pos.entry_atm_iv) / pos.entry_atm_iv * 100.0
                if iv_now is not None and pos.entry_atm_iv
                else None
            )
            attribution = None
            if spot_now is not None and pos.entry_spot and iv_now is not None and pos.entry_atm_iv:
                held_days = (datetime.now(_IST) - pos.entered_at).total_seconds() / 86400.0
                attribution = pnl_attribution_native(
                    self._native_greeks(pos),
                    spot_move=spot_now - pos.entry_spot,
                    iv_change_points=(iv_now - pos.entry_atm_iv) * 100.0,
                    days=max(held_days, 0.0),
                )
            pnl = realized_pnl if realized_pnl is not None else 0.0
            findings = run_autopsy(
                regime_at_entry=pos.entry_regime,
                regime_turned_trending=(
                    last_regime.endswith("TRENDING") if last_regime is not None else None
                ),
                target_delta=pos.entry_short_delta,
                short_strike_was_breached=pos.was_breached,
                sold_expecting_iv_drop=pos.direction == "credit",
                iv_change_pct=iv_change_pct,
                closed_at_pct_of_max=(
                    pnl / pos.entry_premium * 100.0
                    if realized_pnl is not None
                    and pos.direction == "credit"
                    and pos.entry_premium > 0
                    else None
                ),
                would_have_captured_holding_to_expiry_pct=None,
                adjustments_made=pos.adjustments_made,
                pnl_with_adjustments=pnl,
                estimated_pnl_without_adjustment=None,
                delta_pnl=attribution.delta_pnl if attribution else None,
                gamma_pnl=attribution.gamma_pnl if attribution else None,
                theta_pnl=attribution.theta_pnl if attribution else None,
                vega_pnl=attribution.vega_pnl if attribution else None,
            )
            for f in findings:
                _LOG.info(
                    "seller_desk_autopsy id=%s q=%s finding=%s",
                    pos.position_id,
                    f.question,
                    f.finding,
                )
                if self._repo is not None:
                    await self._repo.insert_learning_finding(
                        pos.position_id, f.question, f.finding, f.confidence
                    )
        except Exception as exc:  # noqa: BLE001 — autopsy must never affect a close
            _LOG.warning("seller_desk_autopsy_failed id=%s err=%s", pos.position_id, exc)

    def _log_greeks_advisories(self) -> None:
        """Portfolio Greeks vs the weekly budgets (options_spec.md 8): advisories at 80% of
        budget, breach above it. Advisory only -- reducing a position is position_manager's
        job; auto-hedging via futures does not exist (no futures order path)."""
        carry = [p for p in self.positions.values() if not is_same_day_position(p)]
        same_day = [p.position_id for p in self.positions.values() if is_same_day_position(p)]
        if same_day:
            _LOG.debug(
                "seller_desk_greeks_scope carry=%d same_day_excluded=%s", len(carry), same_day
            )
        if not carry:
            return
        rs = self.portfolio_greeks()
        portfolio = PortfolioGreeksRs(rs.net_delta, rs.net_gamma, rs.net_theta, rs.net_vega)
        legs = []
        for pos in carry:
            p = to_rupees(self._native_greeks(pos), self._spot_for(pos))
            legs.append(
                LegGreekInputs(
                    pos.position_id, p.net_delta, p.net_gamma, p.net_theta, p.net_vega, 1, 1
                )
            )
        budget = self._greeks_budget
        for adv in (
            check_delta_budget(portfolio, budget.delta),
            check_vega_budget(portfolio, budget.vega, legs),
            check_gamma_budget(portfolio, budget.gamma, legs),
        ):
            if adv.level != "OK":
                _LOG.warning(
                    "seller_desk_greeks_%s dim=%s %s contributor=%s",
                    adv.level.lower(),
                    adv.dimension,
                    adv.message,
                    adv.largest_contributor_position_id,
                )

    async def _maybe_record_attribution(self, today: date, now: datetime | None) -> None:
        """Once per day after 15:20 IST: write the day's Greeks P&L attribution
        (options_pnl_attribution, spec section 8). Uses entry-time Greeks x the day's spot /
        ATM-IV change since first observation; a documented approximation (Greeks are not
        refreshed intraday)."""
        if self._repo is None or now is None or self._attribution_day == today:
            return
        if (now.hour, now.minute) < (15, 20) or not self.positions:
            return
        totals = [0.0, 0.0, 0.0, 0.0]  # delta, gamma, theta, vega pnl
        native_sum = PortfolioGreeks()
        for underlying in {p.underlying for p in self.positions.values()}:
            ref = self._day_ref.get(underlying)
            spot_now = self._spot.get(underlying)
            iv_now = self._atm_iv.get(underlying)
            if ref is None or ref[0] != today or spot_now is None:
                continue
            _, spot0, iv0 = ref
            native = PortfolioGreeks()
            for p in (p for p in self.positions.values() if p.underlying == underlying):
                n = self._native_greeks(p)
                native.net_delta += n.net_delta
                native.net_gamma += n.net_gamma
                native.net_theta += n.net_theta
                native.net_vega += n.net_vega
            a = pnl_attribution_native(
                native,
                spot_move=spot_now - spot0,
                iv_change_points=((iv_now - iv0) * 100.0) if iv_now is not None and iv0 else 0.0,
                days=1.0,
            )
            for i, v in enumerate((a.delta_pnl, a.gamma_pnl, a.theta_pnl, a.vega_pnl)):
                totals[i] += v
            native_sum.net_delta += native.net_delta
            native_sum.net_gamma += native.net_gamma
            native_sum.net_theta += native.net_theta
            native_sum.net_vega += native.net_vega
        try:
            await self._repo.upsert_pnl_attribution(
                today,
                net_delta=native_sum.net_delta,
                net_gamma=native_sum.net_gamma,
                net_theta=native_sum.net_theta,
                net_vega=native_sum.net_vega,
                delta_pnl=totals[0],
                gamma_pnl=totals[1],
                theta_pnl=totals[2],
                vega_pnl=totals[3],
            )
            self._attribution_day = today
            _LOG.info(
                "seller_desk_pnl_attribution day=%s delta=%.0f gamma=%.0f theta=%.0f vega=%.0f",
                today,
                *totals,
            )
        except Exception as exc:  # noqa: BLE001 — reporting only
            _LOG.warning("seller_desk_attribution_persist_failed err=%s", exc)

    def _reset_realized_day(self, today: date) -> None:
        self._realized_day = today
        self._realized_today_by_mode = {}
        self._realized_today_by_strategy = {}
        self._realized_today_by_key = {}

    def _add_realized(
        self,
        pnl: float,
        structure_type: str | None = None,
        key: str | None = None,
        *,
        is_paper: bool | None = None,
    ) -> None:
        """Book a closed position's realized P&L in ITS mode (``is_paper``; None = the desk's)."""
        mode = self._is_paper if is_paper is None else is_paper
        today = datetime.now(_IST).date()
        if self._realized_day != today:
            self._reset_realized_day(today)
        self._realized_today_by_mode[mode] = self._realized_today_by_mode.get(mode, 0.0) + pnl
        if key is not None:
            self._realized_today_by_key[key] = self._realized_today_by_key.get(key, 0.0) + pnl
        if structure_type is not None:
            sk = (_registry_strategy_for(structure_type), mode)
            self._realized_today_by_strategy[sk] = (
                self._realized_today_by_strategy.get(sk, 0.0) + pnl
            )

    async def _seed_strategy_daily_loss(self, today: date) -> None:
        """Restore each registry strategy's today-so-far REALIZED loss from the DB
        (self._repo.realized_pnl_by_structure_closed_on), and halt any strategy that's
        already past its per-strategy daily-loss cap on realized alone -- so a restart
        can never hand a killed strategy a fresh chance just because the in-memory
        latch was forgotten. Open-position unrealized loss is picked up by the very
        next sweep_strategy_daily_loss() cycle, same limitation _realized_today_by_mode itself
        already has on restore."""
        if self._repo is None:
            return
        by_strategy: dict[tuple[str, bool], float] = {}
        for mode in (True, False):
            by_structure = await self._repo.realized_pnl_by_structure_closed_on(
                today, is_paper=mode
            )
            for structure_type, pnl in by_structure.items():
                sk = (_registry_strategy_for(structure_type), mode)
                by_strategy[sk] = by_strategy.get(sk, 0.0) + pnl
        self._realized_today_by_strategy = by_strategy
        from src.risk.budget import get_budget as _rb_get_budget
        from src.risk.budget import get_current_equity as _rb_get_equity

        _opts = _rb_get_budget().options
        _eq = _rb_get_equity()
        for sk, pnl in by_strategy.items():
            cap = _opts.max_loss_per_day_for(sk[0], _eq)
            if cap > 0 and -pnl >= cap:
                self._strategy_halted_day[sk] = today
                _LOG.error(
                    "seller_desk_strategy_daily_loss_halt_restored strategy=%s mode=%s "
                    "realized=%.0f cap=%.0f",
                    sk[0],
                    "paper" if sk[1] else "live",
                    pnl,
                    cap,
                )

    def shared_risk_ceiling_reason(
        self, candidate_max_loss: float, *, equity_key: str | None = None
    ) -> str | None:
        """config/capital.json options.max_share_of_shared_risk (Layer 2, "if every
        open options structure hits its own stop, what's the worst case"): the sum of
        every open structure's own defined max loss, plus this candidate, must fit
        under the ceiling. MAX LOSS, never ``entry_margin``: that holds the broker's margin
        (many times the loss of a defined-risk spread) earlier. Returns a block reason, or None.

        ``equity_key`` (per_broker_equity, a live entry): the ceiling is that broker's own
        equity share and only that broker's open structures count; unknown equity blocks."""
        from src.risk.budget import get_budget as _rb_get_budget

        _equity = self._equity_for(equity_key)
        if equity_key is not None and _equity <= 0:
            return f"broker_equity_unknown key={equity_key}"
        ceiling = _rb_get_budget().options.max_share_of_shared_risk_rupees(_equity)
        if ceiling <= 0:
            return None
        # options_intraday_short_premium and the expiry-day fly are exempt from every total/slot
        # cap and must not eat the headroom of the desk's other structures either: their risk is
        # their own defined loss.
        open_total = self._open_shared_risk(equity_key)
        projected = open_total + candidate_max_loss
        if projected > ceiling:
            return (
                f"shared_risk_ceiling open=Rs{open_total:.0f} candidate=Rs"
                f"{candidate_max_loss:.0f} projected=Rs{projected:.0f} > ceiling=Rs{ceiling:.0f}"
            )
        return None

    def _open_shared_risk(self, equity_key: str | None) -> float:
        return sum(
            _open_max_loss(p)
            for p in self.positions.values()
            if p.strategy_type
            not in (*SHORT_PREMIUM_TYPES, EXPIRY_DAY_TYPE, WEEKLY_CONDOR_TYPE, BUYER_TYPE)
            and (equity_key is None or self._pos_equity_key(p) == equity_key)
        )

    def _lots_within_shared_risk(self, loss_per_lot: float, equity_key: str | None) -> int:
        """Most lots whose max loss fits the room left under the shared-risk ceiling."""
        from src.risk.budget import get_budget as _rb_get_budget

        equity = self._equity_for(equity_key)
        ceiling = _rb_get_budget().options.max_share_of_shared_risk_rupees(equity)
        if loss_per_lot <= 0 or ceiling <= 0 or (equity_key is not None and equity <= 0):
            return 0
        return max(0, int((ceiling - self._open_shared_risk(equity_key)) / loss_per_lot + 1e-9))

    def strategy_halted_reason(
        self, name: str, today: date, is_paper: bool | None = None
    ) -> str | None:
        """Why `name` (a registry strategy) may NOT open a new position right now, or
        None. Mirrors entries_blocked_reason's segment-wide version, scoped to one
        strategy; checked by each hosted/desk entry path before building a candidate."""
        mode = self._is_paper if is_paper is None else is_paper
        if self._strategy_halted_day.get((name, mode)) == today:
            return "strategy_daily_loss_cap"
        return None

    async def sweep_strategy_daily_loss(
        self, today: date, current_prices: dict[str, float]
    ) -> None:
        """config/capital.json options.max_loss_per_day_per_strategy: when
        ONE registry strategy's realized + open MTM loss today reaches its own cap,
        close THAT strategy's open positions only and latch it off until the next
        trading day -- every other strategy keeps trading. Called once per orchestrator
        sweep, same cadence as sweep_portfolio_risk (the segment-wide backstop).

        per_broker_equity: a strategy's LIVE positions are capped on their broker's own
        equity; a broker whose equity is unknown is skipped this sweep (its entries are
        already blocked by CRM G1; positions are never force-closed on missing data)."""
        from src.risk.budget import get_budget as _rb_get_budget
        from src.risk.budget import get_current_equity as _rb_get_equity

        _opt_budget = _rb_get_budget().options
        _legacy_equity = _rb_get_equity()
        by_strategy: dict[tuple[tuple[str, bool], str | None], list[OpenPosition]] = {}
        for pos in self.positions.values():
            sk = (_registry_strategy_for(pos.strategy_type), self._pos_is_paper(pos))
            by_strategy.setdefault((sk, self._pos_equity_key(pos)), []).append(pos)
        for (sk, key), positions in by_strategy.items():
            name = sk[0]
            if self._strategy_halted_day.get(sk) == today:
                continue
            if key is None:
                cap = _opt_budget.max_loss_per_day_for(name, _legacy_equity)
            else:
                _key_equity = self._equity_for(key)
                if _key_equity <= 0:
                    _LOG.warning(
                        "seller_desk_strategy_daily_loss_skipped strategy=%s key=%s "
                        "reason=broker_equity_unknown",
                        name,
                        key,
                    )
                    continue
                cap = _opt_budget.max_loss_per_day_for(name, _key_equity)
            # Short-premium positions carry their planned worst loss (meta designed_max_loss): the cap is
            # never below 1.25x it, so budget can't cut a trade that is running as designed.
            designed = sum(float(p.meta.get("designed_max_loss") or 0.0) for p in positions)
            cap = max(cap, DESIGNED_LOSS_CAP_BUFFER * designed)
            if cap <= 0:
                continue
            unrealized = sum(self._unrealized_pnl(p, current_prices) for p in positions)
            loss_today = self._realized_today_by_strategy.get(sk, 0.0) + unrealized
            if -loss_today < cap:
                continue
            self._strategy_halted_day[sk] = today
            _LOG.error(
                "seller_desk_strategy_daily_loss_halt strategy=%s mode=%s realized=%.0f "
                "unrealized=%.0f cap=%.0f positions=%d",
                name,
                "paper" if sk[1] else "live",
                self._realized_today_by_strategy.get(sk, 0.0),
                unrealized,
                cap,
                len(positions),
            )
            for pos in positions:
                await self._close_isolated(pos.position_id, reason="STRATEGY_DAILY_LOSS")

    def entries_blocked_reason(
        self,
        today: date,
        available_margin: float,
        is_paper: bool | None = None,
        *,
        breaker_cuts_size: bool = False,
    ) -> str | None:
        """Why NEW entries are blocked right now, or None. Existing positions are
        never touched by these blocks -- only new risk is refused.

        - daily P&L breaker (options_spec.md 11.5): latched for the day by
          sweep_portfolio_risk().
        - margin cushion (options_spec.md 11): hysteresis block below
          ``margin.margin_cushion_minimum_pct``.
        - gap stress test: only when ``portfolio_risk.gap_risk_enforce`` is true.
        """
        mode = self._is_paper if is_paper is None else is_paper  # every check is per mode
        # OPTIONS KILL SWITCH (operator, src/options/options_kill_switch.py): refuses every new options entry of
        # the scoped mode until Resume / 00:00 IST -- before any other check, never softened by breaker_cuts_size.
        killed = _kill_switch.entries_blocked(bool(mode), today)
        if killed:
            return killed
        # breaker_cuts_size: same-day short premium -- the caller cuts to MIN_LOTS instead.
        if self._entries_halted_by_mode.get(mode) == today and not breaker_cuts_size:
            _LOG.debug("entries_blocked_reason_found reason=daily_pnl_circuit_breaker")
            return "daily_pnl_circuit_breaker"
        committed = sum(
            p.entry_margin for p in self.positions.values() if self._pos_is_paper(p) == mode
        )
        block_pct = float(_seller_settings.margin_settings().get("margin_cushion_minimum_pct", 20))
        margin_blocked, margin_reason = new_entries_blocked(
            available_margin,
            committed,
            currently_blocked=self._margin_blocked_by_mode.get(mode, False),
            block_cushion_pct=block_pct,
        )
        self._margin_blocked_by_mode[mode] = margin_blocked
        _LOG.debug(
            "entries_blocked_reason_received available_margin=%.0f committed=%.0f "
            "block_cushion_pct=%.1f margin_blocked=%s gap_blocked=%s",
            available_margin,
            committed,
            block_pct,
            margin_blocked,
            self._gap_blocked_by_mode.get(mode, False),
        )
        if margin_blocked:
            _LOG.debug(
                "entries_blocked_reason_found reason=margin_cushion detail=%s", margin_reason
            )
            return f"margin_cushion ({margin_reason})"
        if self._gap_blocked_by_mode.get(mode, False):
            _LOG.debug("entries_blocked_reason_found reason=gap_risk_stress_test")
            return "gap_risk_stress_test"
        return None

    def _per_broker_daily_loss_breaker(
        self, today: date, current_prices: dict[str, float], halt_pct: float
    ) -> None:
        """per_broker_equity: the desk's daily-loss breaker per live broker -- that broker's
        realized (this process) + open MTM against ITS equity. A breach latches entries off
        for that broker only (checked in _execute_and_record) until the next trading day. The
        combined breaker above still runs as before."""
        unrealized_by_key: dict[str, float] = {}
        for p in self.positions.values():
            k = self._pos_equity_key(p)
            if k is not None:
                unrealized_by_key[k] = unrealized_by_key.get(k, 0.0) + self._unrealized_pnl(
                    p, current_prices
                )
        for key in set(unrealized_by_key) | set(self._realized_today_by_key):
            if self._entries_halted_keys.get(key) == today:
                continue
            equity = self._equity_for(key)
            if equity <= 0:
                continue  # unknown equity: CRM G1 already blocks this broker's entries
            realized = self._realized_today_by_key.get(key, 0.0)
            unrealized = unrealized_by_key.get(key, 0.0)
            halted, reason = circuit_breaker_check(realized, unrealized, equity, halt_pct=halt_pct)
            if halted:
                self._entries_halted_keys[key] = today
                _LOG.error(
                    "seller_desk_daily_loss_halt key=%s %s realized=%.0f unrealized=%.0f",
                    key,
                    reason,
                    realized,
                    unrealized,
                )

    async def sweep_portfolio_risk(
        self,
        *,
        today: date,
        current_prices: dict[str, float],
        chains: dict[str, OptionChain],
        now: datetime | None = None,
    ) -> None:
        """Portfolio-level safety sweep (options_spec.md 11.5), run once per
        orchestrator loop after the per-position sweeps.

        1. Daily P&L breaker: today's realized + open mark-to-market loss vs
           ``portfolio_risk.daily_loss_halt_pct`` of options_capital. On breach,
           NEW entries are latched off until the next trading day.
        2. Gap stress test on the open book (entry-time Greeks x lots): the
           worst 5%/10% loss is always logged; blocks entries only when
           ``portfolio_risk.gap_risk_enforce`` is true.
        """
        cfg = _seller_settings.portfolio_risk()
        for _u, _c in chains.items():
            self._observe_chain(_u, _c, today)
        self._log_greeks_advisories()
        await self._maybe_record_attribution(today, now)
        if self._realized_day != today:
            self._reset_realized_day(today)
        # earlier: config/capital.json (src/risk/budget.py) is now the ONE source for
        # this threshold -- was options_settings.json portfolio_risk.daily_loss_halt_pct
        # x options_capital_rupees, which had silently drifted from the (also now
        # RiskBudget-sourced) G1 check in crm.py, each measured against a different base.
        from src.risk.budget import get_budget as _rb_get_budget
        from src.risk.budget import get_current_equity as _rb_get_equity

        _equity = _rb_get_equity()
        _all_strategies_pct = _rb_get_budget().options.max_loss_per_day_all_strategies_pct
        # One breaker PER MODE: that mode's realized + that mode's open MTM. A paper loss never
        # halts live entries (and vice versa).
        for mode in (True, False):
            realized = self._realized_today_by_mode.get(mode, 0.0)
            unrealized = sum(
                self._unrealized_pnl(p, current_prices)
                for p in self.positions.values()
                if self._pos_is_paper(p) == mode
            )
            halted, reason = circuit_breaker_check(
                realized,
                unrealized,
                _equity,
                halt_pct=_all_strategies_pct,
            )
            if halted and self._entries_halted_by_mode.get(mode) != today:
                self._entries_halted_by_mode[mode] = today
                _LOG.error(
                    "seller_desk_daily_loss_halt mode=%s %s realized=%.0f unrealized=%.0f",
                    "paper" if mode else "live",
                    reason,
                    realized,
                    unrealized,
                )
        if self.per_broker_equity:
            self._per_broker_daily_loss_breaker(today, current_prices, _all_strategies_pct)

        self._gap_blocked_by_mode = {}
        # Overnight gap stress = CARRY book only; a same-day position is flat before any overnight gap.
        carry_book = [p for p in self.positions.values() if not is_same_day_position(p)]
        for underlying, mode in {(p.underlying, self._pos_is_paper(p)) for p in carry_book}:
            chain = chains.get(underlying)
            if chain is None:
                continue
            atm_iv = chain.atm_iv() or self._atm_iv.get(underlying)
            if atm_iv is None:
                _LOG.warning(
                    "seller_desk_gap_stress_skipped underlying=%s reason=no_atm_iv", underlying
                )
                continue
            book = [
                p
                for p in carry_book
                if p.underlying == underlying and self._pos_is_paper(p) == mode
            ]
            results = run_gap_stress_test(
                chain.spot,
                net_delta=sum(self._native_greeks(p).net_delta for p in book),
                net_gamma=sum(self._native_greeks(p).net_gamma for p in book),
                net_vega=sum(self._native_greeks(p).net_vega for p in book),
                atm_iv=atm_iv,
            )
            blocked, gap_reason = gap_blocking_check(
                results, self._options_capital, is_banknifty="BANKNIFTY" in underlying.upper()
            )
            _LOG.info(
                "seller_desk_gap_stress underlying=%s mode=%s worst5=%.0f worst10=%.0f "
                "blocked=%s (%s)",
                underlying,
                "paper" if mode else "live",
                min((r.pnl for r in results if r.gap_pct == 0.05), default=0.0),
                min((r.pnl for r in results if r.gap_pct == 0.10), default=0.0),
                blocked,
                gap_reason,
            )
            if blocked and bool(cfg.get("gap_risk_enforce", False)):
                self._gap_blocked_by_mode[mode] = True

    def _unrealized_pnl(self, pos: OpenPosition, current_prices: dict[str, float]) -> float:
        total = 0.0
        for leg in pos.protection_legs + pos.income_legs:
            current = current_prices.get(leg.tradingsymbol, leg.premium)
            if leg.direction == "BUY":
                total += (current - leg.premium) * leg.quantity  # long gains as price rises
            else:
                total += (leg.premium - current) * leg.quantity  # short gains as price falls
        return total + pos.closed_pnl  # legs already stopped out still count toward the day's MTM

    async def close_single_leg(
        self,
        pos: OpenPosition,
        leg: OptionLeg,
        *,
        ltp: float | None,
        now: datetime,
        reason: str,
        trigger: float | None = None,
    ) -> bool:
        """Close ONE leg of an open position at market -- for ANY strategy -- and do everything a leg close
        needs, once, here: move it to ``pos.closed_legs`` with its exit price/time/reason, persist it (a
        restart must not re-open it), and send the realised-P&L Telegram alert. False (leg left open, the
        caller retries next tick) when the broker call fails.

        Live: the broker's own net position is read first. A leg it already shows flat (closed
        outside the agent, e.g. manually in Kite) is booked once confirmed and NO order is sent: a
        market close of a flat leg OPENS a new position. A book that matches neither stays put."""
        async with self._pos_lock(pos.position_id):
            return await self._close_single_leg_locked(
                pos, leg, ltp=ltp, now=now, reason=reason, trigger=trigger
            )

    async def _close_single_leg_locked(
        self,
        pos: OpenPosition,
        leg: OptionLeg,
        *,
        ltp: float | None,
        now: datetime,
        reason: str,
        trigger: float | None,
    ) -> bool:
        # Another path may have closed this while we waited for the lock: a second market
        # order would open a new position.
        if (
            leg not in pos.income_legs
            and leg not in pos.protection_legs
            or leg.tradingsymbol in (pos.meta.get("close_sent") or {})
        ):
            return True
        executor = self._executor_for_position(pos)
        if executor is None:
            return False  # logged CRITICAL; the caller retries next tick
        if _xstop.live_stop(pos, leg.tradingsymbol) is not None and await _xstop.poll_stop(
            self, pos, leg, now
        ):
            return True  # the exchange already stopped it: booked at its real fill, no order
        if not self._pos_is_paper(pos):
            _booked, blocked = await self._sync_position_with_broker(
                pos,
                now=now,
                ltps={leg.tradingsymbol: ltp} if ltp is not None else None,
                closing=True,
            )
            if leg not in pos.income_legs and leg not in pos.protection_legs:
                return True  # already flat at the broker: booked as EXTERNAL_CLOSE, no order
            if leg.tradingsymbol in blocked:
                return False  # flat-unconfirmed or unreconciled: never a blind order
        xrow = _xstop.live_stop(pos, leg.tradingsymbol)
        if xrow is not None:
            # Single-owner rule: re-price the resting stop itself, never a second exit order.
            price = _xstop.limit_for(
                ltp if ltp is not None else float(xrow["limit"]), float(xrow["buffer_pct"])
            )
            try:
                fill = await executor.close_via_stop(
                    leg, str(xrow["order_id"]), price, pos.position_id
                )
            except Exception as exc:  # noqa: BLE001 -- the caller alerts and retries
                _LOG.error(
                    "seller_desk_leg_close_via_stop_failed id=%s leg=%s order_id=%s err=%s",
                    pos.position_id,
                    leg.tradingsymbol,
                    xrow["order_id"],
                    exc,
                )
                return False
            pos.meta.get(_xstop.META_KEY, {}).pop(leg.tradingsymbol, None)
            await self._record_leg_exit(
                pos,
                leg,
                float(fill if fill is not None else (ltp if ltp is not None else leg.premium)),
                now=now,
                reason=reason,
                trigger=trigger,
                estimated=leg.tradingsymbol in getattr(executor, "estimated_closes", ()),
                exit_method="exchange",
                stop_order_id=str(xrow["order_id"]),
            )
            return True
        hint = getattr(executor, "hint_prices", None)
        paper_px: float | None = None
        if ltp is not None and callable(hint):
            # Paper: fill at the price the decision saw PLUS modelled slippage (a stop = market order into a
            # moving book), never at the trigger/LTP itself -- paper must not flatter a stop (see paper_slippage).
            paper_px = paper_close_price(ltp, leg.direction, stop=trigger is not None)
            hint({leg.tradingsymbol: paper_px})
        try:
            fill = await executor.close_leg(leg, pos.position_id)
        except Exception as exc:  # noqa: BLE001 -- the caller alerts and retries; never silent
            _LOG.error(
                "seller_desk_leg_close_failed id=%s leg=%s err=%s",
                pos.position_id,
                leg.tradingsymbol,
                exc,
            )
            return False
        exit_premium = float(
            fill if fill is not None else (ltp if ltp is not None else leg.premium)
        )
        await self._record_leg_exit(
            pos,
            leg,
            exit_premium,
            now=now,
            reason=reason,
            trigger=trigger,
            estimated=leg.tradingsymbol in getattr(executor, "estimated_closes", ()),
            paper_slippage=(
                round(paper_px - ltp, 4)
                if paper_px is not None and ltp is not None and self._pos_is_paper(pos)
                else None
            ),
        )
        return True

    def _register_whatif(
        self,
        pos: OpenPosition,
        closed: list[tuple[OptionLeg, float, float | None]],
        reason: str,
    ) -> None:
        """Hand the legs this exit just closed to the what-if recorder (record only; never raises).
        ``closed`` = (leg, fill price, price the decision saw or None)."""
        try:
            now = datetime.now(_IST)
            legs = []
            for leg, px, decision_px in closed:
                row: dict[str, Any] = {
                    "symbol": leg.tradingsymbol,
                    "side": leg.direction,
                    "qty": leg.quantity,
                    "entry_px": leg.premium,
                    "exit_px": px,
                }
                if decision_px is not None:
                    row["decision_px"] = round(decision_px, 4)
                legs.append(row)
            intraday = pos.strategy_type in SHORT_PREMIUM_TYPES or is_strangle_position(
                pos, EXPIRY_DAY_TYPE
            )
            _whatif.register(
                _whatif.ExitEvent(
                    event_id=_whatif.make_event_id(pos.position_id, legs, now),
                    kind="OPTIONS",
                    position_id=pos.position_id,
                    strategy=pos.strategy_type,
                    is_paper=self._pos_is_paper(pos),
                    reason=reason,
                    exited_at=now,
                    horizon_end=_whatif.horizon_end_for(
                        "OPTIONS", intraday=intraday, exited_at=now, expiry=pos.expiry
                    ),
                    legs=legs,
                    context={
                        "underlying": pos.underlying,
                        "expiry": pos.expiry.isoformat(),
                        "entered_at": pos.entered_at.isoformat(),
                        "minutes_since_market_open": now.hour * 60 + now.minute - 555,
                        "breach_streak": self._breach_streak.get(pos.position_id, 0),
                        "income_leg_deltas": {
                            lg.tradingsymbol: round(lg.delta, 3) for lg in pos.income_legs
                        },
                    },
                )
            )
        except Exception as exc:  # noqa: BLE001 -- the recorder must never touch a trade
            _LOG.warning("exit_whatif_register_failed id=%s err=%s", pos.position_id, exc)

    async def _record_leg_exit(
        self,
        pos: OpenPosition,
        leg: OptionLeg,
        exit_premium: float,
        *,
        now: datetime,
        reason: str,
        trigger: float | None,
        estimated: bool,
        paper_slippage: float | None = None,
        exit_method: str | None = None,
        stop_order_id: str | None = None,
    ) -> None:
        """Move a closed leg to ``pos.closed_legs``, persist it, log it and send its Telegram alert.
        ``exit_method`` "exchange" marks a close made by (or through) the leg's resting exchange stop."""
        rec: dict[str, Any] = {
            "tradingsymbol": leg.tradingsymbol,
            "instrument_type": leg.instrument_type,
            "strike": leg.strike,
            "direction": leg.direction,
            "lots": leg.lots,
            "lot_size": leg.lot_size,
            "premium": leg.premium,
            "delta": leg.delta,
            "product": leg.product,
            "exit_premium": exit_premium,
            "exit_at": now.isoformat(),
            "reason": reason,
            "trigger": trigger,
        }
        if paper_slippage is not None:
            rec["paper_slippage"] = paper_slippage
        rec["exit_method"] = exit_method or "engine"
        if stop_order_id is not None:
            rec["stop_order_id"] = stop_order_id
        if estimated:
            rec["exit_estimated"] = True
        if leg.tradingsymbol in pos.meta.get("qty_from_broker", []):
            rec["qty_from_broker"] = True
        (pos.income_legs if leg in pos.income_legs else pos.protection_legs).remove(leg)
        pos.closed_legs.append(rec)
        self._register_whatif(
            pos,
            [
                (
                    leg,
                    exit_premium,
                    exit_premium - paper_slippage if paper_slippage is not None else None,
                )
            ],
            reason,
        )
        slip = (exit_premium - trigger) if trigger is not None else None
        if slip is not None and trigger:
            # One line per stop exit for the slippage scorecard (scripts/reports/stop_slippage_scorecard.py).
            _LOG.warning(
                "stop_exit_measured id=%s type=%s mode=%s broker=%s method=%s leg=%s trigger=%.2f "
                "fill=%.2f slip_pct=%.2f",
                pos.position_id,
                pos.strategy_type,
                "paper" if self._pos_is_paper(pos) else "live",
                pos.exec_broker or "-",
                rec["exit_method"],
                leg.tradingsymbol,
                trigger,
                exit_premium,
                (slip if leg.direction == "SELL" else -slip) / trigger * 100.0,
            )
        _LOG.warning(
            "seller_desk_leg_closed id=%s type=%s leg=%s reason=%s entry=%.2f trigger=%s exit=%.2f "
            "slippage_vs_trigger=%s booked=%.0f",
            pos.position_id,
            pos.strategy_type,
            leg.tradingsymbol,
            reason,
            leg.premium,
            f"{trigger:.2f}" if trigger is not None else "-",
            exit_premium,
            f"{slip:+.2f}" if slip is not None else "-",
            pos.closed_pnl,
        )
        if self._repo is not None:
            try:
                await self._repo.record_leg_exit(pos.position_id, rec)
            except Exception as exc:  # noqa: BLE001 -- order already placed; restart would see the leg open
                _LOG.error("seller_desk_leg_exit_persist_failed id=%s err=%s", pos.position_id, exc)
        try:
            qty = leg.lots * leg.lot_size
            sign = 1.0 if leg.direction == "BUY" else -1.0
            notify(
                EventKind.PARTIAL_BOOK,
                is_paper=self._pos_is_paper(pos),
                agent_trade_id=pos.position_id,
                symbol=leg.tradingsymbol,
                segment=Segment.OPTIONS,
                dedupe_key=f"legclose:{pos.position_id}:{leg.tradingsymbol}",
                leg_label=_alert_leg_name(
                    pos.underlying, pos.expiry, leg.strike, leg.instrument_type
                ),
                strategy_name=_alert_strategy_name(pos.strategy_type),
                side=leg.direction,
                qty=qty,
                entry=leg.premium,
                exit=exit_premium,
                reason=reason,
                realized_pnl=sign * (exit_premium - leg.premium) * qty,
            )
        except Exception:  # notify() must never fail the trade path
            pass

    # ── Broker truth: a live leg closed OUTSIDE the agent (manually in Kite, broker RMS) ──────
    # A short leg squared off by hand at the broker used to stay "open" here, and the time exit
    # then BOUGHT it again, opening a fresh long. Nothing compared open option legs with the
    # broker's own book.

    def _pos_lock(self, position_id: str) -> asyncio.Lock:
        lock = self._pos_locks.get(position_id)
        if lock is None:
            lock = self._pos_locks[position_id] = asyncio.Lock()
        return lock

    def _expected_live_net(self, exec_broker: str | None) -> dict[str, int]:
        """What OUR open live legs on `exec_broker` say its book should hold, per "EXCH:SYMBOL",
        signed (+ long, - short). Legs whose close order was already sent are excluded."""
        expected: dict[str, int] = {}
        for other in (*self.positions.values(), *self.held_positions.values()):
            if self._pos_is_paper(other) or other.exec_broker != exec_broker:
                continue
            other_sent = other.meta.get("close_sent") or {}
            for leg in other.income_legs + other.protection_legs:
                if leg.tradingsymbol not in other_sent:
                    k = _net_key(leg.tradingsymbol)
                    expected[k] = expected.get(k, 0) + _signed_qty(leg)
        return expected

    async def _sync_position_with_broker(
        self,
        pos: OpenPosition,
        *,
        now: datetime,
        ltps: dict[str, float] | None = None,
        closing: bool = False,
    ) -> tuple[int, set[str]]:
        """Compare each open leg of a LIVE position with its broker's net book.

        Broker == ours: open, nothing to do. Broker == ours minus this leg: the leg was closed
        outside the agent -- booked as EXTERNAL_CLOSE (exit at LTP, marked estimated so the
        closed fill sweep replaces it with the broker's real fill) once a SECOND read at least
        one fastest-loop tick later still shows it flat (a single read right after an entry
        fill can lag). Broker holds a different quantity the same way round: the exit (``closing``)
        sends the broker's quantity (a shortfall is confirmed by a second read too). Anything else:
        CRITICAL alert, the leg is never auto-traded.

        Returns (legs booked, legs blocked from any automated order this time). An unreadable
        book, or an instrument absent from it, checks nothing: the caller behaves as before."""
        executor = self._executor_for_position(pos)
        fetch = getattr(executor, "net_quantities", None)
        if executor is None or fetch is None:
            return 0, set()
        try:
            net = await fetch()
        except Exception as exc:  # noqa: BLE001 -- unknown book: decide nothing from it
            _LOG.warning("seller_desk_broker_sync_unread id=%s err=%r", pos.position_id, exc)
            return 0, set()
        expected = self._expected_live_net(pos.exec_broker)
        sent = pos.meta.get("close_sent") or {}
        booked, blocked = 0, set()
        mono = _monotonic()
        for leg in list(pos.income_legs + pos.protection_legs):
            if leg.tradingsymbol in sent:
                continue
            k = _net_key(leg.tradingsymbol)
            ours, at_broker = expected.get(k, 0), net.get(k)
            seen_key = (pos.position_id, leg.tradingsymbol)
            if at_broker is None or at_broker == ours:
                self._flat_seen.pop(seen_key, None)
                continue
            if _xstop.live_stop(pos, leg.tradingsymbol) is not None:
                # A leg owning a resting exchange stop: the stop's own state decides. Filled -> booked at
                # its real fill (never EXTERNAL_CLOSE); still working / part-filled -> no order from here.
                if await _xstop.poll_stop(self, pos, leg, now):
                    self._flat_seen.pop(seen_key, None)
                    expected[k] = ours - _signed_qty(leg)
                    booked += 1
                elif not closing:  # a close re-prices this same order for its remaining qty
                    blocked.add(leg.tradingsymbol)
                    _LOG.warning(
                        "seller_desk_leg_exchange_stop_working id=%s leg=%s broker_net=%d "
                        "expected=%d -- no order; the stop or its rescue closes it",
                        pos.position_id,
                        leg.tradingsymbol,
                        at_broker,
                        ours,
                    )
                continue
            if at_broker == ours - _signed_qty(leg):
                first = self._flat_seen.setdefault(seen_key, mono)
                if mono - first < _FLAT_CONFIRM_S:
                    blocked.add(leg.tradingsymbol)
                    _LOG.warning(
                        "seller_desk_leg_flat_at_broker id=%s leg=%s broker_net=%d expected=%d "
                        "-- no order sent; booked once a second read confirms",
                        pos.position_id,
                        leg.tradingsymbol,
                        at_broker,
                        ours,
                    )
                    continue
                px = (ltps or {}).get(leg.tradingsymbol)
                if px is None:
                    px = await _last_price(executor, leg.tradingsymbol)
                await self._record_leg_exit(
                    pos,
                    leg,
                    float(px if px is not None else leg.premium),
                    now=now,
                    reason="EXTERNAL_CLOSE",
                    trigger=None,
                    estimated=True,
                )
                self._flat_seen.pop(seen_key, None)
                expected[k] = ours - _signed_qty(leg)
                booked += 1
                _LOG.warning(
                    "seller_desk_leg_closed_outside_agent id=%s leg=%s broker_net=%d expected=%d "
                    "exit_estimate=%s -- booked, no order sent",
                    pos.position_id,
                    leg.tradingsymbol,
                    at_broker,
                    ours,
                    px,
                )
                continue
            lots = await self._broker_exit_lots(executor, pos, leg, net)
            if lots is not None:
                if lots < leg.lots and mono - self._flat_seen.setdefault(seen_key, mono) < (
                    _FLAT_CONFIRM_S
                ):
                    blocked.add(leg.tradingsymbol)
                elif closing:
                    expected[k] = ours - _signed_qty(leg)
                    self._set_exit_lots(pos, leg, lots)
                    expected[k] += _signed_qty(leg)
                else:
                    self._alert_broker_qty(pos, leg, at_broker, ours)
                continue
            self._flat_seen.pop(seen_key, None)
            blocked.add(leg.tradingsymbol)
            _LOG.critical(
                "seller_desk_leg_broker_mismatch id=%s leg=%s broker_net=%d expected=%d or %d "
                "-- no automated order for this leg until the books match",
                pos.position_id,
                leg.tradingsymbol,
                at_broker,
                ours,
                ours - _signed_qty(leg),
            )
            try:
                from src.infrastructure import operator_alerts  # noqa: PLC0415

                operator_alerts.raise_alert(
                    f"Options {pos.position_id}: leg {leg.tradingsymbol} does not match "
                    f"{pos.exec_broker or 'the broker'} (broker net {at_broker}, agent expects "
                    f"{ours}). No automated order on it until they match -- check it in the "
                    f"broker terminal.",
                    source=f"options_leg_broker_mismatch:{pos.position_id}:{leg.tradingsymbol}",
                    tier="CRITICAL",
                    dedupe_seconds=3600,
                )
            except Exception as aerr:  # noqa: BLE001 -- the CRITICAL log already fired
                _LOG.error("seller_desk_broker_mismatch_alert_failed err=%s", aerr)
        return booked, blocked

    async def _broker_exit_lots(
        self, executor: Any, pos: OpenPosition, leg: OptionLeg, net: dict[str, int]
    ) -> int | None:
        """The lots an exit of ``leg`` must send, from the broker's book (see _exit_lots)."""
        k = _net_key(leg.tradingsymbol)
        by_product = getattr(executor, "product_quantities", None)
        if by_product is None:
            held = net.get(k)
        else:
            try:
                held = (await by_product()).get((k, leg.product))
            except Exception as exc:  # noqa: BLE001 -- unknown book: decide nothing from it
                _LOG.warning("seller_desk_broker_sync_unread id=%s err=%r", pos.position_id, exc)
                return None
        if held is None:
            return None
        others = sum(
            _signed_qty(o)
            for p in (*self.positions.values(), *self.held_positions.values())
            if not self._pos_is_paper(p) and p.exec_broker == pos.exec_broker
            for o in p.income_legs + p.protection_legs
            if o is not leg
            and o.product == leg.product
            and _net_key(o.tradingsymbol) == k
            and o.tradingsymbol not in (p.meta.get("close_sent") or {})
        )
        return _exit_lots(held, others, leg)

    def _set_exit_lots(self, pos: OpenPosition, leg: OptionLeg, lots: int) -> None:
        """Make the exit send what the broker holds (operator decision)."""
        if lots == leg.lots:
            return
        msg = (
            f"Options {pos.position_id}: exiting {lots} lot(s) of {leg.tradingsymbol} as "
            f"{pos.exec_broker or 'the broker'} holds (record had {leg.lots}). P&L of the difference "
            f"uses the agent's entry price."
        )
        _LOG.warning("seller_desk_leg_exit_qty_from_broker %s", msg)
        leg.lots = lots
        pos.meta["qty_from_broker"] = sorted(
            {*pos.meta.get("qty_from_broker", []), leg.tradingsymbol}
        )
        from src.infrastructure import operator_alerts  # noqa: PLC0415

        operator_alerts.raise_alert(
            msg,
            source=f"options_leg_broker_qty:{pos.position_id}:{leg.tradingsymbol}",
            display={"mode": "LIVE"},
            tier="CRITICAL",
            dedupe_seconds=3600,
        )

    def _alert_broker_qty(
        self, pos: OpenPosition, leg: OptionLeg, at_broker: int, ours: int
    ) -> None:
        """Broker and record differ while the position is open: say so before the exit does."""
        _LOG.warning(
            "seller_desk_leg_broker_qty_differs id=%s leg=%s broker_net=%d expected=%d "
            "-- the exit will send the broker's quantity",
            pos.position_id,
            leg.tradingsymbol,
            at_broker,
            ours,
        )
        from src.infrastructure import operator_alerts  # noqa: PLC0415

        operator_alerts.raise_alert(
            f"Options {pos.position_id}: {pos.exec_broker or 'the broker'} holds {at_broker} of "
            f"{leg.tradingsymbol}, the agent's record is {ours}. The agent's stop / exit will close "
            f"the broker's {leg.product} quantity; the stop level stays on the agent's entry price.",
            source=f"options_leg_broker_differs:{pos.position_id}:{leg.tradingsymbol}",
            tier="CRITICAL",
            dedupe_seconds=3600,
        )

    async def sync_with_broker(self) -> int:
        """Every open LIVE position vs its broker's own book (run every 30 s by the orchestrator).
        Legs closed outside the agent are booked; a position left with no legs is closed
        (EXTERNAL_CLOSE) with no order. Returns the number of positions closed. A position whose
        close is in progress is skipped this round (its own close does the same check)."""
        closed = 0
        for position_id, pos in list(self.positions.items()):
            if self._pos_is_paper(pos):
                continue
            lock = self._pos_lock(position_id)
            if lock.locked():
                continue
            try:
                async with lock:
                    if position_id not in self.positions:
                        continue
                    booked, _ = await self._sync_position_with_broker(pos, now=datetime.now(_IST))
                    if booked and not pos.income_legs and not pos.protection_legs:
                        await self._close_position_locked(position_id, reason="EXTERNAL_CLOSE")
                        closed += 1
            except Exception as exc:  # noqa: BLE001 -- isolate; retried next round
                _LOG.error("seller_desk_broker_sync_failed id=%s err=%r", position_id, exc)
        return closed

    async def _hold_partial_close(
        self, pos: OpenPosition, failed_leg: OptionLeg, exc: BaseException, *, reason: str
    ) -> None:
        """A close failed after some legs were already sent: HOLD the position (persisted,
        survives a restart) and raise one CRITICAL operator alert. _resolve_held_positions
        finishes the close each sweep (live: after reconciling with the broker); it, like the
        operator close, sends only the legs not yet sent."""
        if not pos.hold:
            pos.hold_reason = "partial_close"
            self.positions.pop(pos.position_id, None)
            self.held_positions[pos.position_id] = pos
        pos.meta["hold_reason"] = "partial_close"
        if self._repo is not None:
            try:
                await self._repo.set_legs_meta(pos.position_id, {"hold_reason": "partial_close"})
            except Exception as perr:  # noqa: BLE001 -- in-memory hold still stops retries
                _LOG.error(
                    "seller_desk_partial_close_hold_persist_failed id=%s err=%s",
                    pos.position_id,
                    perr,
                )
        sent = sorted((pos.meta.get("close_sent") or {}).keys())
        remaining = [
            lg.tradingsymbol
            for lg in pos.income_legs + pos.protection_legs
            if lg.tradingsymbol not in sent
        ]
        _LOG.critical(
            "seller_desk_partial_close_on_hold id=%s mode=%s broker=%s close_reason=%s "
            "failed_leg=%s err=%r sent=%s still_open=%s -- ON HOLD; the close resumes "
            "automatically each sweep (live: once the broker's positions confirm the open legs)",
            pos.position_id,
            "paper" if self._pos_is_paper(pos) else "live",
            pos.exec_broker,
            reason,
            failed_leg.tradingsymbol,
            exc,
            sent,
            remaining,
        )
        try:
            from src.infrastructure import operator_alerts  # noqa: PLC0415

            operator_alerts.raise_alert(
                f"Options position {pos.position_id} PARTLY CLOSED ({reason}): close of "
                f"{failed_leg.tradingsymbol} failed ({exc!r}). Sent: {sent}; still open: "
                f"{remaining}. ON HOLD -- the close of the rest resumes automatically each "
                f"sweep (live: once {pos.exec_broker or 'paper'}'s positions confirm which "
                f"legs are still open).",
                source=f"options_partial_close:{pos.position_id}",
                tier="CRITICAL",
                dedupe_seconds=4 * 3600,
            )
        except Exception as aerr:  # noqa: BLE001 -- the CRITICAL log already fired
            _LOG.error("seller_desk_partial_close_alert_failed err=%s", aerr)

    async def _resolve_held_positions(self) -> None:
        """Every sweep: finish each partial close automatically. Paper: the ledger is exact, so
        the legs not yet sent are closed. Live: each unsent leg is first checked against the
        broker's own net position (Kite = truth); a leg the broker already shows flat is marked
        sent, an open one is closed. A broker position that matches neither (e.g. a manual
        trade in the same strike) stays on hold with a CRITICAL alert -- never a blind order."""
        for position_id, pos in list(self.held_positions.items()):
            if pos.hold_reason != "partial_close":
                continue
            try:
                if not self._pos_is_paper(pos) and not await self._reconcile_unsent_legs(pos):
                    continue
                await self._close_position(position_id, reason="PARTIAL_CLOSE_RESUMED")
            except Exception as exc:  # noqa: BLE001 -- isolate; retried next sweep
                _LOG.error("seller_desk_partial_close_resume_failed id=%s err=%r", position_id, exc)

    async def _reconcile_unsent_legs(self, pos: OpenPosition) -> bool:
        """Live partial close: mark legs the broker already shows closed as sent. True = every
        unsent leg is known (resume the close); False = unknown, stays held (alerted)."""
        executor = self._executor_for_position(pos, allow_held=True)
        if executor is None:
            return False
        try:
            net = await executor.net_quantities()
        except Exception as exc:  # noqa: BLE001 -- unknown: never send blindly
            _LOG.error(
                "seller_desk_partial_close_reconcile_failed id=%s err=%r", pos.position_id, exc
            )
            return False

        def _key(sym: str) -> str:
            return sym if ":" in sym else f"NFO:{sym}"

        def _signed(leg: OptionLeg) -> int:
            return leg.quantity if leg.direction == "BUY" else -leg.quantity

        # What OUR open legs say the broker should hold, per instrument, for this broker only.
        expected: dict[str, int] = {}
        for other in (*self.positions.values(), *self.held_positions.values()):
            if self._pos_is_paper(other) or other.exec_broker != pos.exec_broker:
                continue
            other_sent = other.meta.get("close_sent") or {}
            for leg in other.income_legs + other.protection_legs:
                if leg.tradingsymbol not in other_sent:
                    k = _key(leg.tradingsymbol)
                    expected[k] = expected.get(k, 0) + _signed(leg)
        sent: dict[str, float | None] = dict(pos.meta.get("close_sent") or {})
        for leg in pos.income_legs + pos.protection_legs:
            if leg.tradingsymbol in sent:
                continue
            k = _key(leg.tradingsymbol)
            ours = expected.get(k, 0)
            # Absent from the broker's book = UNKNOWN, never "flat": an empty/failed positions
            # response must not mark a short leg closed (that would leave it naked).
            at_broker = net.get(k)
            if at_broker is None:
                pass  # falls through to the unreconciled hold below
            elif at_broker == ours:
                continue  # still open at the broker: the resumed close sends it
            elif at_broker == ours - _signed(leg):
                sent[leg.tradingsymbol] = None  # already closed at the broker; fill unknown
                expected[k] = ours - _signed(leg)
                continue
            if at_broker is not None:
                lots = await self._broker_exit_lots(executor, pos, leg, net)
                seen = (pos.position_id, leg.tradingsymbol)
                if lots is not None and (
                    lots >= leg.lots
                    or _monotonic() - self._flat_seen.setdefault(seen, _monotonic())
                    >= _FLAT_CONFIRM_S
                ):
                    expected[k] = ours - _signed(leg)
                    self._set_exit_lots(pos, leg, lots)
                    expected[k] += _signed(leg)
                    continue
            _LOG.critical(
                "seller_desk_partial_close_unreconciled id=%s leg=%s broker_net=%s expected=%d "
                "-- stays ON HOLD, no order sent",
                pos.position_id,
                leg.tradingsymbol,
                at_broker,
                ours,
            )
            try:
                from src.infrastructure import operator_alerts  # noqa: PLC0415

                operator_alerts.raise_alert(
                    f"Options position {pos.position_id}: cannot reconcile leg "
                    f"{leg.tradingsymbol} with {pos.exec_broker} (broker net {at_broker}, "
                    f"expected {ours} or {ours - _signed(leg)}). ON HOLD, no order sent -- fix "
                    f"at the broker; it resumes automatically once the numbers match.",
                    source=f"options_partial_close_unreconciled:{pos.position_id}",
                    tier="CRITICAL",
                    dedupe_seconds=4 * 3600,
                )
            except Exception as aerr:  # noqa: BLE001 -- the CRITICAL log already fired
                _LOG.error("seller_desk_partial_close_alert_failed err=%s", aerr)
            return False
        if sent != (pos.meta.get("close_sent") or {}):
            pos.meta["close_sent"] = dict(sent)
            if self._repo is not None:
                await self._repo.set_legs_meta(pos.position_id, {"close_sent": dict(sent)})
        return True

    async def _hint_paper_close(self, executor: Any, leg: OptionLeg, reason: str) -> None:
        """Paper fills at the current price PLUS modelled slippage (doubled for a stop); the
        weekly condor hints its own."""
        try:
            mark = await executor.last_price(leg.tradingsymbol)
            if mark is not None:
                stop = any(k in reason.upper() for k in ("STOP", "LOSS", "DELTA", "BREACH"))
                executor.hint_prices(
                    {leg.tradingsymbol: paper_close_price(float(mark), leg.direction, stop=stop)}
                )
        except Exception as exc:  # noqa: BLE001 -- the close matters more than the simulated price
            _LOG.warning("paper_close_hint_failed leg=%s err=%s", leg.tradingsymbol, exc)

    async def _close_isolated(self, position_id: str, *, reason: str) -> None:
        """_close_position for the sweeps: a refused or unfilled close is alerted and retried
        next sweep, and the remaining positions are still managed."""
        try:
            await self._close_position(position_id, reason=reason)
        except Exception as exc:  # noqa: BLE001
            _LOG.error("seller_desk_close_failed id=%s reason=%s err=%r", position_id, reason, exc)
            from src.infrastructure import operator_alerts  # noqa: PLC0415

            operator_alerts.raise_alert(
                f"Options {position_id}: close ({reason}) failed: {exc}. Retried next sweep; "
                "check the broker if it repeats.",
                source=f"options_close_failed:{position_id}",
                tier="CRITICAL",
                dedupe_seconds=1800,
            )

    async def _close_through_stop(
        self, executor: Any, pos: OpenPosition, leg: OptionLeg, xrow: dict[str, Any]
    ) -> float | None:
        """Close a leg that owns a resting exchange stop through that order (src/options/exchange_stop.py),
        priced off the live quote (the stop's own limit when no quote). Drops the stop from meta once done."""
        ltp: float | None = None
        try:
            ltp = await executor.last_price(leg.tradingsymbol)
        except Exception as exc:  # noqa: BLE001 -- priced off the stop's limit instead
            _LOG.warning("seller_desk_stop_close_ltp_failed leg=%s err=%s", leg.tradingsymbol, exc)
        price = _xstop.limit_for(
            ltp if ltp is not None else float(xrow["limit"]), float(xrow["buffer_pct"])
        )
        fill: float | None = await executor.close_via_stop(
            leg, str(xrow["order_id"]), price, pos.position_id
        )
        pos.meta.get(_xstop.META_KEY, {}).pop(leg.tradingsymbol, None)
        return fill

    async def _close_position(self, position_id: str, *, reason: str) -> None:
        async with self._pos_lock(position_id):
            await self._close_position_locked(position_id, reason=reason)

    async def _close_position_locked(self, position_id: str, *, reason: str) -> None:
        pos = self.positions.get(position_id)
        held_ok = reason in ("OPERATOR_CLOSE", "PARTIAL_CLOSE_RESUMED", _kill_switch.KILL_REASON)
        if pos is None and held_ok:
            pos = self.held_positions.get(position_id)  # a held position exits ONLY this way
        if pos is None:
            return
        close_exec = self._executor_for_position(pos, allow_held=held_ok)
        if close_exec is None:
            return  # logged CRITICAL; kept open so the next sweep tries again
        now_x = datetime.now(_IST)
        for leg in list(pos.income_legs):
            if _xstop.live_stop(pos, leg.tradingsymbol) is not None:
                await _xstop.poll_stop(
                    self, pos, leg, now_x
                )  # a fill the exchange made is booked first
        if not pos.hold and not pos.meta.get("close_sent") and not self._pos_is_paper(pos):
            # Broker truth first: legs already flat there are booked, never re-sent.
            _booked, blocked = await self._sync_position_with_broker(
                pos, now=datetime.now(_IST), closing=True
            )
            if blocked:
                raise RuntimeError(
                    f"close of {position_id}: legs {sorted(blocked)} not confirmed at the "
                    f"broker -- no order sent, retried next sweep"
                )
        realized_pnl = 0.0
        pnl_complete = True
        exit_prices: dict[str, float] = {}
        # Legs whose close order the broker already accepted (this attempt or an earlier one that
        # failed part-way / a process that died mid-close). Never sent again: a second market
        # close of a leg that is already flat OPENS a new position (a naked short on a long wing).
        sent: dict[str, float | None] = dict(pos.meta.get("close_sent") or {})
        # SHORT (income) legs first: a short is always closed while its long wing is still held,
        # so a failure part-way can leave a surplus long, never a naked short.
        for leg in pos.income_legs + pos.protection_legs:
            if leg.tradingsymbol in sent:
                exit_price = sent[leg.tradingsymbol]
            else:
                if self._pos_is_paper(pos) and not reason.startswith("WEEKLY_CONDOR"):
                    await self._hint_paper_close(close_exec, leg, reason)
                try:
                    xrow = _xstop.live_stop(pos, leg.tradingsymbol)
                    if xrow is not None:  # single owner: re-price the resting stop, no second order
                        exit_price = await self._close_through_stop(close_exec, pos, leg, xrow)
                    else:
                        exit_price = await close_exec.close_leg(leg, position_id)
                except Exception as exc:
                    if sent:
                        await self._hold_partial_close(pos, leg, exc, reason=reason)
                    raise
                sent[leg.tradingsymbol] = exit_price
                pos.meta["close_sent"] = dict(sent)
                if self._repo is not None:
                    try:  # recorded BEFORE the next leg is sent, so a restart never re-sends it
                        await self._repo.set_legs_meta(position_id, {"close_sent": dict(sent)})
                    except Exception as exc:  # noqa: BLE001 -- order already placed; memory holds it
                        _LOG.error(
                            "seller_desk_close_progress_persist_failed id=%s leg=%s err=%s",
                            position_id,
                            leg.tradingsymbol,
                            exc,
                        )
            if exit_price is None:
                pnl_complete = False
                continue
            exit_prices[leg.tradingsymbol] = exit_price
            # BUY (long) leg profits when price rises; SELL (short) leg
            # profits when price falls.
            sign = 1.0 if leg.direction == "BUY" else -1.0
            realized_pnl += sign * (exit_price - leg.premium) * leg.quantity
        realized_pnl += (
            pos.closed_pnl
        )  # per-leg stops (options_intraday_short_premium) closed earlier
        # Per-leg realised P&L of the whole structure (legs closed earlier + the ones closed now), so the
        # EXIT alert shows where the total came from.
        leg_pnls: list[dict[str, Any]] = [
            {
                "leg": _alert_leg_name(
                    pos.underlying, pos.expiry, float(c["strike"]), c["instrument_type"]
                ),
                "pnl": (1.0 if c.get("direction") == "BUY" else -1.0)
                * (float(c["exit_premium"]) - float(c["premium"]))
                * int(c.get("lots", 1))
                * int(c.get("lot_size", 1)),
            }
            for c in pos.closed_legs
        ]
        for lg in pos.protection_legs + pos.income_legs:
            if lg.tradingsymbol in exit_prices:
                leg_pnls.append(
                    {
                        "leg": _alert_leg_name(
                            pos.underlying, pos.expiry, lg.strike, lg.instrument_type
                        ),
                        "pnl": (1.0 if lg.direction == "BUY" else -1.0)
                        * (exit_prices[lg.tradingsymbol] - lg.premium)
                        * lg.quantity,
                    }
                )
        charges: dict[str, float] | None = None
        _broker: str | None = None
        if pnl_complete:
            # Entry + exit order per leg, legs stopped out earlier included. realized_pnl stays gross.
            from src.risk.real_pnl import active_broker, options_trade_charges

            # The position's own live broker's rate card (as before when it is the legacy one).
            _broker = (
                pos.exec_broker
                if pos.exec_broker and not self._pos_is_paper(pos)
                else active_broker(for_paper=self._pos_is_paper(pos))
            )
            charge_legs = [
                (
                    str(c["direction"]),
                    float(c["premium"]),
                    float(c["exit_premium"]),
                    int(c.get("lots", 1)) * int(c.get("lot_size", 1)),
                )
                for c in pos.closed_legs
            ] + [
                (lg.direction, lg.premium, exit_prices[lg.tradingsymbol], lg.quantity)
                for lg in pos.protection_legs + pos.income_legs
                if lg.tradingsymbol in exit_prices
            ]
            charges = options_trade_charges(charge_legs, _broker).as_dict()
        (self.held_positions if pos.hold else self.positions).pop(position_id, None)
        if pnl_complete:  # booked in the position's OWN mode (a held row is still ours)
            self._add_realized(
                realized_pnl,
                pos.strategy_type,
                self._pos_equity_key(pos),
                is_paper=self._pos_is_paper(pos),
            )
        if self._repo is not None:
            try:
                await self._repo.close_position(
                    position_id,
                    exit_reason=reason,
                    closed_at=datetime.now(_IST),
                    realized_pnl=realized_pnl if pnl_complete else None,
                    exit_prices=exit_prices,
                    charges_breakdown=charges,
                    broker=_broker,
                )
            except Exception as exc:  # noqa: BLE001 — persistence is best-effort, never blocks a close
                _LOG.warning(
                    "seller_desk_position_close_persist_failed id=%s err=%s", position_id, exc
                )
        _LOG.warning(
            "seller_desk_position_closed id=%s reason=%s realized_pnl=%s",
            position_id,
            reason,
            f"{realized_pnl:.0f}" if pnl_complete else "incomplete",
        )
        self._register_whatif(
            pos,
            [
                (lg, exit_prices[lg.tradingsymbol], self._last_marks.get(lg.tradingsymbol))
                for lg in pos.income_legs + pos.protection_legs
                if lg.tradingsymbol in exit_prices
            ],
            reason,
        )
        self._breach_streak.pop(position_id, None)
        await self._run_autopsy(pos, realized_pnl if pnl_complete else None)
        try:
            # Multi-leg structure -- no single entry/exit price to show (unlike
            # format_exit's equity entry_px->exit_px line), so those fields are
            # omitted; net_pnl covers it. A leg whose LTP-at-close fetch failed
            # (pnl_complete=False) leaves realized_pnl partial -- reported as 0
            # rather than a silently-wrong partial figure.
            notify(
                EventKind.EXIT,
                is_paper=self._pos_is_paper(pos),
                agent_trade_id=position_id,
                symbol=pos.underlying,
                segment=Segment.OPTIONS,
                dedupe_key=f"exit:{position_id}",
                reason=reason,
                net_pnl=realized_pnl if pnl_complete else 0.0,
                leg_pnls=leg_pnls,
                strategy_name=_alert_strategy_name(pos.strategy_type),
            )
        except Exception:  # notify() must never fail the trade path
            pass
