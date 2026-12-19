"""options_intraday_short_premium -- daily intraday NIFTY option-selling strategy hosted inside SellerDesk.

NAMING: deliberately generic. The same code is a short STRADDLE (ce_offset = pe_offset = 0), a short
STRANGLE (the default, +150 / -150 around ATM) or an iron fly/condor (wing_points > 0), depending only on
config -- so it is named for what it does (intraday, sells premium), not for one structure.

Rules (frozen, docs/hypotheses/I_options_intraday_short_premium.md): at ``entry_time`` sell the
ATM+``ce_offset`` call and ATM+``pe_offset`` put on the nearest weekly expiry; every leg carries its OWN
stop (``sl_pct`` % of its entry premium); a stopped leg is closed alone; optionally everything is booked
when total profit reaches ``target_pct`` % of the credit; whatever is left is closed
at ``exit_time``. No rolls/adjustments.

Runs daily and is exempt from open-position / trades-per-day / exposure caps (CRM
``_UNCAPPED_OPTIONS_STRATEGIES``); it still obeys the kill switch, its own per-strategy daily-loss
cap, the segment daily-loss breaker and the real-margin check. Naked (``wing_points`` 0) is allowed
ONLY because ``allow_naked`` is explicitly true -- the executor's other callers are untouched.

The 5-minute desk loop cannot hit a 10:30 entry or a 23% stop (median stop in the real run fires 29 min
after entry), so ``tick()`` is driven by its own fast loop (orchestrator ``_options_intraday_short_premium_loop``).
"""

from __future__ import annotations

import asyncio
import csv
import logging
import math
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from src.market import sessions as _sessions
from src.notifications import EventKind, notify
from src.notifications.events import Segment
from src.options import exchange_stop as _xstop
from src.options import options_daily_book_exit as _book_exit
from src.options import options_kill_switch as _kill_switch
from src.options import seller_settings as _settings
from src.options import survivor_exit as _survivor
from src.options.nfo_chain import index_spot_quote_symbol
from src.options.structure_builder import leg_from_chain_row

if TYPE_CHECKING:
    from src.options.nfo_chain import OptionChain
    from src.options.seller_desk import OpenPosition, SellerDesk
    from src.options.structure_selector import OptionLeg

SHORT_PREMIUM_TYPE = "options_intraday_short_premium"
# Second instance of the same engine with its own config block, registry name and position family
# (hypothesis P: SENSEX ATM straddle, per-leg SL). Everything is parameterised in its settings block.
SHORT_PREMIUM2_TYPE = "options_intraday_short_premium2"
# Weekly ATM straddles with Total-MTM target/SL + Lock & Trail (StockMock runs in scripts/*_StockMock.xlsx).
# Each reads its own options_trading block of the SAME name; every rule lives in that block.
SENSEX_STRADDLE_TYPE = "options_intraday_sensex_straddle"
NIFTY_STRADDLE_TYPE = "options_intraday_nifty_straddle"
INSTANCE_TYPES = (SENSEX_STRADDLE_TYPE, NIFTY_STRADDLE_TYPE)
# Types whose positions carry per-leg stops from the first tick and are managed by this engine.
SHORT_PREMIUM_TYPES = frozenset({SHORT_PREMIUM_TYPE, SHORT_PREMIUM2_TYPE, *INSTANCE_TYPES})
# The expiry-day strangle (config options_expiry_day with structure="strangle") runs on THIS engine under the
# strategy's own name; must equal seller_desk.EXPIRY_DAY_TYPE (seller_desk imports this module, so it cannot be imported here).
EXPIRY_STRANGLE_TYPE = "options_expiry_day"
_IST = ZoneInfo("Asia/Kolkata")
_LOG = logging.getLogger("options.short_premium")
_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_MAX_ENTRY_ATTEMPTS = 2
_MISSING_LTP_ALERT_TICKS = 6


@dataclass(frozen=True)
class ShortPremiumCfg:
    registry_name: str
    underlying: str
    entry_time: dtime
    entry_grace_minutes: int
    exit_time: dtime
    skip_weekdays: frozenset[int]
    ce_offset: float
    pe_offset: float
    sl_pct_ce: float
    sl_pct_pe: float
    target_pct: float
    lots: int
    max_lots: int
    risk_fraction_of_daily_cap: float
    wing_points: float
    allow_naked: bool
    min_leg_premium: float
    min_oi: int
    min_volume: int
    max_spread_pct: float
    max_spread_points: float
    poll_seconds: float
    respect_event_blackout: bool
    llm_shadow: bool
    strategy_type: str = SHORT_PREMIUM_TYPE
    expiry_only: bool = False  # trade only on the underlying's own expiry day
    # Smart SL: a touch of the stop only arms the leg; exit when held at/above it for
    # smart_sl_confirm_seconds, or instantly at sl_pct x smart_sl_hard_multiple.
    smart_sl: bool = False
    smart_sl_confirm_seconds: float = 60.0
    smart_sl_hard_multiple: float = 1.5
    # Hard level also needs confirming for this many seconds (0 = exit on first touch, as before);
    # only sl_pct x smart_sl_cap_multiple then exits instantly, whatever the clock says.
    smart_sl_hard_confirm_seconds: float = 0.0
    smart_sl_cap_multiple: float = 2.5
    # Research telemetry: append spot + per-leg LTP/bid/ask/stop state to data/research/leg_telemetry/<day>.csv
    # every poll while a position is open. Read-only; a failure here never touches the position.
    leg_telemetry: bool = False
    # Position-level rupee exits, entered PER LOT and multiplied by the traded lots at entry (0 = off).
    # MTM = realised (closed legs) + open legs, i.e. StockMock's "Total MTM".
    mtm_target_per_lot: float = 0.0
    mtm_stop_loss_per_lot: float = 0.0
    # Lock & Trail: once MTM reaches lock_trigger, the floor is lock_profit; every further trail_step of
    # peak MTM raises the floor by trail_profit (trail_step 0 = lock only). Exit when MTM <= floor.
    lock_trigger_per_lot: float = 0.0
    lock_profit_per_lot: float = 0.0
    trail_step_per_lot: float = 0.0
    trail_profit_per_lot: float = 0.0
    # After the FIRST short leg is stopped, the other short legs' stop moves to their entry price (cost),
    # first-touch (smart_sl confirm does not apply to it). False = today's behaviour (each leg keeps its sl_pct).
    sl_to_cost_after_first_stop: bool = False
    # After the FIRST short leg is stopped (src/options/survivor_exit.py), each "off" | "record" | "on":
    # ratchet = the survivor's stop follows its lowest price so far; breakeven = close everything once the
    # position is back to zero after all charges. "record" notes the would-be exit and sends no order.
    survivor_ratchet: str = "off"
    survivor_breakeven: str = "off"
    # LIVE legs only: rest each short leg's stop at the exchange as an SL-limit order (limit = trigger x
    # (1 + buffer%)), rescued by re-pricing the same order if it triggers but has not filled after
    # rescue_seconds. Used only on a broker marked exchange_stop_verified (src/options/exchange_stop.py).
    exchange_stop: bool = False
    exchange_stop_limit_buffer_pct: float = 7.0
    exchange_stop_rescue_seconds: float = 2.0


def _hhmm(value: Any, key: str) -> dtime:
    try:
        return datetime.strptime(str(value), "%H:%M").time()
    except ValueError as exc:
        raise ValueError(f"{key}={value!r} is not HH:MM") from exc


def parse_cfg(
    raw: dict[str, Any], *, strategy_type: str = SHORT_PREMIUM_TYPE, expiry_only: bool = False
) -> ShortPremiumCfg:
    """Validate the ``options_intraday_short_premium`` (or, expiry-only, ``options_expiry_day``) block. Raises ValueError with the reason -- a bad edit must
    disable new entries loudly, never trade a half-understood configuration."""
    sl = float(raw.get("sl_pct", 23))
    cfg = ShortPremiumCfg(
        registry_name=str(raw.get("registry_name", strategy_type)),
        underlying=str(raw.get("underlying", "NIFTY")).upper(),
        entry_time=_hhmm(raw.get("entry_time", "10:30"), "entry_time"),
        entry_grace_minutes=int(raw.get("entry_grace_minutes", 5)),
        exit_time=_hhmm(raw.get("exit_time", "15:01"), "exit_time"),
        skip_weekdays=frozenset(
            _WEEKDAYS[str(d).strip().lower()[:3]]
            for d in raw.get("skip_weekdays", [] if expiry_only else ["Wed"])
        ),
        ce_offset=float(raw.get("ce_offset_points", 150)),
        pe_offset=float(raw.get("pe_offset_points", -150)),
        sl_pct_ce=float(raw.get("sl_pct_ce", sl)),
        sl_pct_pe=float(raw.get("sl_pct_pe", sl)),
        target_pct=float(raw.get("target_pct", 0)),
        lots=int(raw.get("lots", 0)),
        max_lots=int(raw.get("max_lots", 5)),
        risk_fraction_of_daily_cap=float(raw.get("risk_fraction_of_daily_cap", 0.8)),
        wing_points=float(raw.get("wing_points", 0)),
        allow_naked=bool(raw.get("allow_naked", False)),
        min_leg_premium=float(raw.get("min_leg_premium", 0.0)),
        min_oi=int(raw.get("min_oi", 500)),
        min_volume=int(raw.get("min_volume", 200)),
        max_spread_pct=float(raw.get("max_spread_pct", 15.0)),
        max_spread_points=float(raw.get("max_spread_points", 0.30)),
        poll_seconds=float(raw.get("poll_seconds", 10)),
        respect_event_blackout=bool(raw.get("respect_event_blackout", False)),
        llm_shadow=bool(raw.get("llm_shadow", True)),
        strategy_type=strategy_type,
        expiry_only=expiry_only,
        smart_sl=bool(raw.get("smart_sl", False)),
        smart_sl_confirm_seconds=float(raw.get("smart_sl_confirm_seconds", 60)),
        smart_sl_hard_multiple=float(raw.get("smart_sl_hard_multiple", 1.5)),
        smart_sl_hard_confirm_seconds=float(raw.get("smart_sl_hard_confirm_seconds", 0)),
        smart_sl_cap_multiple=float(raw.get("smart_sl_cap_multiple", 2.5)),
        leg_telemetry=bool(raw.get("leg_telemetry", False)),
        mtm_target_per_lot=float(raw.get("mtm_target_per_lot", 0)),
        mtm_stop_loss_per_lot=float(raw.get("mtm_stop_loss_per_lot", 0)),
        lock_trigger_per_lot=float(raw.get("lock_trigger_per_lot", 0)),
        lock_profit_per_lot=float(raw.get("lock_profit_per_lot", 0)),
        trail_step_per_lot=float(raw.get("trail_step_per_lot", 0)),
        trail_profit_per_lot=float(raw.get("trail_profit_per_lot", 0)),
        sl_to_cost_after_first_stop=bool(raw.get("sl_to_cost_after_first_stop", False)),
        survivor_ratchet=str(raw.get("survivor_ratchet", "off")),
        survivor_breakeven=str(raw.get("survivor_breakeven", "off")),
        exchange_stop=bool(raw.get("exchange_stop", False)),
        exchange_stop_limit_buffer_pct=float(raw.get("exchange_stop_limit_buffer_pct", 7)),
        exchange_stop_rescue_seconds=float(raw.get("exchange_stop_rescue_seconds", 2)),
    )
    mtm_vals = (
        cfg.mtm_target_per_lot,
        cfg.mtm_stop_loss_per_lot,
        cfg.lock_trigger_per_lot,
        cfg.lock_profit_per_lot,
        cfg.trail_step_per_lot,
        cfg.trail_profit_per_lot,
    )
    if any(v < 0 for v in mtm_vals):
        raise ValueError("mtm_*/lock_*/trail_* must be >= 0 (0 = off)")
    if cfg.lock_trigger_per_lot > 0 and cfg.lock_profit_per_lot >= cfg.lock_trigger_per_lot:
        raise ValueError("lock_profit_per_lot must be < lock_trigger_per_lot")
    if cfg.lock_trigger_per_lot == 0 and (
        cfg.lock_profit_per_lot or cfg.trail_step_per_lot or cfg.trail_profit_per_lot
    ):
        raise ValueError("lock_profit/trail_* need lock_trigger_per_lot > 0")
    if cfg.trail_profit_per_lot > cfg.trail_step_per_lot:
        raise ValueError("trail_profit_per_lot must be <= trail_step_per_lot")
    if not 0 < cfg.smart_sl_confirm_seconds <= 300:
        raise ValueError("smart_sl_confirm_seconds must be in (0, 300]")
    if not 1 < cfg.smart_sl_hard_multiple <= 3:
        # > 1: the hard stop must sit beyond the soft one; <= 3: a naked leg always keeps a near stop
        raise ValueError("smart_sl_hard_multiple must be in (1, 3]")
    if not 0 <= cfg.smart_sl_hard_confirm_seconds <= 60:
        raise ValueError("smart_sl_hard_confirm_seconds must be in [0, 60]")
    if cfg.smart_sl_hard_confirm_seconds > 0 and not (
        cfg.smart_sl_hard_multiple < cfg.smart_sl_cap_multiple <= 4
    ):
        # the instant cap must sit beyond the confirmed hard stop, else the confirm window is dead code
        raise ValueError("smart_sl_cap_multiple must be in (smart_sl_hard_multiple, 4]")
    if not cfg.entry_time < cfg.exit_time:
        raise ValueError("entry_time must be before exit_time")
    # The operator's exit_time is the exit (the expiry guardian defers to it, see
    # SellerDesk._guardian_one); the only hard bound is that the market is still open to fill it.
    from src.market import sessions  # noqa: PLC0415

    # Bound by the EXPIRING-contract close, not the F&O close: on expiry day the traded
    # weekly stops at 15:30 while F&O runs to 15:45, so a 15:35 exit would never fill
    # and the leg would settle at expiry instead.
    fo_close = sessions.expiring_contract_close("nse_fo")
    if cfg.exit_time >= fo_close:
        raise ValueError(f"exit_time must be before the expiring-contract close {fo_close:%H:%M}")
    if not (0 < cfg.sl_pct_ce <= 500 and 0 < cfg.sl_pct_pe <= 500):
        raise ValueError(
            "sl_pct must be in (0, 500] -- a short-premium leg must always have a stop"
        )
    if cfg.target_pct < 0:
        raise ValueError("target_pct must be >= 0 (0 = no profit target)")
    if cfg.lots < 0 or cfg.max_lots < 1:
        raise ValueError("lots must be >= 0 (0 = auto-size from the % budget) and max_lots >= 1")
    if not 0 < cfg.risk_fraction_of_daily_cap <= 1:
        raise ValueError("risk_fraction_of_daily_cap must be in (0, 1]")
    if cfg.wing_points < 0:
        raise ValueError("wing_points must be >= 0")
    if cfg.wing_points == 0 and not cfg.allow_naked:
        raise ValueError("wing_points=0 means naked shorts; set allow_naked=true to opt in")
    if cfg.ce_offset < cfg.pe_offset:
        raise ValueError("ce_offset_points must be >= pe_offset_points (no inverted strikes)")
    if cfg.poll_seconds < 1:
        raise ValueError("poll_seconds must be >= 1")
    for key in ("survivor_ratchet", "survivor_breakeven"):
        if getattr(cfg, key) not in _survivor.MODES:
            raise ValueError(f"{key} must be one of {_survivor.MODES}")
    if not 1 <= cfg.exchange_stop_limit_buffer_pct <= 20:
        # the buffer is only the worst accepted price; below 1% a spike skips the limit every time
        raise ValueError("exchange_stop_limit_buffer_pct must be in [1, 20]")
    if not 1 <= cfg.exchange_stop_rescue_seconds <= 10:
        raise ValueError("exchange_stop_rescue_seconds must be in [1, 10]")
    return cfg


_last_cfg_error: str | None = None


def load_cfg() -> ShortPremiumCfg | None:
    """The live config, or None when the block is absent/disabled/invalid (invalid is logged once)."""
    global _last_cfg_error
    raw = _settings.short_premium()
    if not raw.get("enabled", False):
        return None
    try:
        cfg = parse_cfg(raw)
    except (ValueError, KeyError) as exc:
        if str(exc) != _last_cfg_error:
            _LOG.error(
                "options_intraday_short_premium_config_invalid err=%s -- new entries disabled", exc
            )
            _last_cfg_error = str(exc)
        return None
    _last_cfg_error = None
    return cfg


_last_cfg2_error: str | None = None


def load_cfg2() -> ShortPremiumCfg | None:
    """The second instance's config (``options_intraday_short_premium2`` block), or None when the block is
    absent/disabled/invalid. Same validation as the first; every rule (SL, entry/exit time, offsets, weekdays,
    underlying) is read from the block on each tick, so edits apply with no restart."""
    global _last_cfg2_error
    raw = _settings.short_premium2()
    if not raw.get("enabled", False):
        return None
    try:
        cfg = parse_cfg(raw, strategy_type=SHORT_PREMIUM2_TYPE)
    except (ValueError, KeyError) as exc:
        if str(exc) != _last_cfg2_error:
            _LOG.error(
                "options_intraday_short_premium2_config_invalid err=%s -- new entries disabled", exc
            )
            _last_cfg2_error = str(exc)
        return None
    _last_cfg2_error = None
    return cfg


_last_instance_error: dict[str, str] = {}


def load_instance_cfg(strategy_type: str) -> ShortPremiumCfg | None:
    """Config of one of INSTANCE_TYPES (block of the same name in options_trading), or None when the block
    is absent/disabled/invalid (invalid logged once per distinct error). Read every tick: edits apply live.
    """
    raw = _settings.instance_block(strategy_type)
    if not raw.get("enabled", False):
        return None
    try:
        cfg = parse_cfg(raw, strategy_type=strategy_type)
    except (ValueError, KeyError) as exc:
        if str(exc) != _last_instance_error.get(strategy_type):
            _LOG.error("%s_config_invalid err=%s -- new entries disabled", strategy_type, exc)
            _last_instance_error[strategy_type] = str(exc)
        return None
    _last_instance_error.pop(strategy_type, None)
    return cfg


_last_expiry_cfg_error: str | None = None


def load_expiry_cfg() -> ShortPremiumCfg | None:
    """The expiry-day strangle's config (``options_expiry_day`` block, ``structure`` = "strangle"), or None when
    the block is absent/disabled/another structure/invalid. Same validation as the daily strategy.
    """
    global _last_expiry_cfg_error
    raw = _settings.expiry_day()
    if not raw.get("enabled", False) or str(raw.get("structure", "butterfly")) != "strangle":
        return None
    try:
        # ``wing_points`` in this block is the legacy butterfly's; the strangle has its own key (default 0 = naked,
        # which parse_cfg then requires ``allow_naked`` for).
        mapped = {**raw, "wing_points": raw.get("strangle_wing_points", 0)}
        cfg = parse_cfg(mapped, strategy_type=EXPIRY_STRANGLE_TYPE, expiry_only=True)
    except (ValueError, KeyError) as exc:
        if str(exc) != _last_expiry_cfg_error:
            _LOG.error(
                "options_expiry_day_strangle_config_invalid err=%s -- new entries disabled", exc
            )
            _last_expiry_cfg_error = str(exc)
        return None
    _last_expiry_cfg_error = None
    return cfg


def is_strangle_position(pos: Any, strategy_type: str) -> bool:
    """True when ``pos`` is run by this engine. The expiry-day type is shared with the legacy butterfly, which
    has no per-leg stops; only strangle rows carry the ``sl_pct`` meta frozen at entry."""
    if pos.strategy_type != strategy_type:
        return False
    return strategy_type in SHORT_PREMIUM_TYPES or "sl_pct" in pos.meta


def _state_attrs(cfg_type: str) -> tuple[str, str, str]:
    """Names of the desk's per-strategy (attempts, entered_day, missed_day) fields."""
    if cfg_type == SHORT_PREMIUM_TYPE:
        return "_short_premium_attempts", "_short_premium_entered_day", "_short_premium_missed_day"
    if cfg_type == SHORT_PREMIUM2_TYPE:
        return (
            "_short_premium2_attempts",
            "_short_premium2_entered_day",
            "_short_premium2_missed_day",
        )
    if cfg_type == SENSEX_STRADDLE_TYPE:
        return (
            "_sensex_straddle_attempts",
            "_sensex_straddle_entered_day",
            "_sensex_straddle_missed_day",
        )
    if cfg_type == NIFTY_STRADDLE_TYPE:
        return (
            "_nifty_straddle_attempts",
            "_nifty_straddle_entered_day",
            "_nifty_straddle_missed_day",
        )
    return (
        "_expiry_strangle_attempts",
        "_expiry_strangle_entered_day",
        "_expiry_strangle_missed_day",
    )


def _q_desc(q: Any) -> str:
    return "none" if q is None else f"bid={q.bid:g}/ask={q.ask:g}/oi={q.oi}/vol={q.volume}"


def _quote_ok(
    quote: Any, *, min_oi: int, min_volume: int, max_spread_pct: float, max_spread_points: float
) -> bool:
    """This strategy's own liquidity test. The shared row_is_liquid() demands a <=5% bid-ask spread,
    which a RsN-5 expiry-day leg (26% of days, cheaper leg median RsN at 10:30) fails on a RsN
    spread -- a skipped day for a harmless reason. Pass when the spread is within max_spread_pct OR
    within max_spread_points absolute; OI/volume floors stay."""
    if quote is None or quote.bid <= 0.0 or quote.ask <= 0.0:
        return False
    if quote.oi < min_oi or quote.volume < min_volume:
        return False
    spread = quote.ask - quote.bid
    mid = (quote.ask + quote.bid) / 2.0
    return bool(
        spread <= max_spread_points or (mid > 0.0 and spread / mid * 100.0 <= max_spread_pct)
    )


def build_short_premium_legs(
    chain: OptionChain,
    lots: int,
    *,
    ce_offset: float,
    pe_offset: float,
    wing_points: float,
    min_oi: int = 500,
    min_volume: int = 200,
    max_spread_pct: float = 15.0,
    max_spread_points: float = 0.30,
    why: list[str] | None = None,
) -> tuple[list[OptionLeg], list[OptionLeg]] | None:
    """(protection, income) legs: SELL ATM+offset CE and PE, optional BUY wings ``wing_points``
    beyond each short. ATM = listed strike nearest spot. None when any strike/quote/liquidity is
    missing -- never a substituted strike, so the traded structure is always the tested one."""
    why = why if why is not None else []
    rows = [r for r in chain.strikes if r.call is not None and r.put is not None]
    if not rows:
        why.append("no strike has both a call and a put quote")
        return None
    atm = min(rows, key=lambda r: abs(r.strike - chain.spot)).strike
    by_strike = {r.strike: r for r in chain.strikes}
    ce_row, pe_row = by_strike.get(atm + ce_offset), by_strike.get(atm + pe_offset)
    if ce_row is None or pe_row is None:
        why.append(f"strike missing: atm={atm:g} ce={atm + ce_offset:g} pe={atm + pe_offset:g}")
        return None

    def _ok(quote: Any) -> bool:
        return _quote_ok(
            quote,
            min_oi=min_oi,
            min_volume=min_volume,
            max_spread_pct=max_spread_pct,
            max_spread_points=max_spread_points,
        )

    if not (_ok(ce_row.call) and _ok(pe_row.put)):
        why.append(
            f"illiquid: ce={_q_desc(ce_row.call)} pe={_q_desc(pe_row.put)} "
            f"limits=oi>={min_oi} vol>={min_volume} spread<={max_spread_pct:g}% or {max_spread_points:g}pt"
        )
        return None
    income = [
        leg_from_chain_row(pe_row, "PE", "SELL", lots, chain.lot_size),
        leg_from_chain_row(ce_row, "CE", "SELL", lots, chain.lot_size),
    ]
    protection: list[OptionLeg | None] = []
    if wing_points > 0:
        wc, wp = (
            by_strike.get(ce_row.strike + wing_points),
            by_strike.get(pe_row.strike - wing_points),
        )
        if wc is None or wp is None or not (_ok(wc.call) and _ok(wp.put)):
            return None
        protection = [
            leg_from_chain_row(wp, "PE", "BUY", lots, chain.lot_size),
            leg_from_chain_row(wc, "CE", "BUY", lots, chain.lot_size),
        ]
    if any(leg is None for leg in income + protection):
        return None
    return [leg for leg in protection if leg is not None], [
        leg for leg in income if leg is not None
    ]


def open_legs_credit(legs: list[OptionLeg]) -> float:
    """Net premium received on these legs in rupees (short legs +, long wings -)."""
    return sum(
        (1.0 if leg.direction == "SELL" else -1.0) * leg.premium * leg.quantity for leg in legs
    )


def sl_pct_for(cfg: ShortPremiumCfg, kind: str) -> float:
    return cfg.sl_pct_ce if kind == "CE" else cfg.sl_pct_pe


def stop_trigger(premium: float, sl_pct: float) -> float:
    """Price at/above which a short leg is stopped: entry premium x (1 + sl_pct/100)."""
    return premium * (1.0 + sl_pct / 100.0)


def sl_defined_max_loss(income: list[OptionLeg], cfg: ShortPremiumCfg) -> float:
    """Rupees lost if every short leg is stopped exactly at its trigger -- the SL-DEFINED risk
    (not structural: a gap through a stop loses more). Fed to CRM as the trade's risk."""
    return sum(
        (stop_trigger(leg.premium, sl_pct_for(cfg, leg.instrument_type)) - leg.premium)
        * leg.quantity
        for leg in income
    )


def in_entry_window(now: datetime, cfg: ShortPremiumCfg) -> bool:
    start = datetime.combine(now.date(), cfg.entry_time, tzinfo=_IST)
    return start <= now < start + timedelta(minutes=cfg.entry_grace_minutes)


def seconds_to_next_boundary(now: datetime) -> float | None:
    """Seconds until the next configured entry_time / exit_time today of any strategy this engine runs (None
    when none is left). The loop sleeps no longer than this, so entries and time exits fire at the exact
    second instead of up to poll_seconds late."""
    best: float | None = None
    cfgs = (
        load_cfg(),
        load_cfg2(),
        *(load_instance_cfg(t) for t in INSTANCE_TYPES),
        load_expiry_cfg(),
    )
    for cfg in cfgs:
        if cfg is None:
            continue
        for t in (cfg.entry_time, cfg.exit_time):
            delta = (datetime.combine(now.date(), t, tzinfo=_IST) - now).total_seconds()
            if delta > 0 and (best is None or delta < best):
                best = delta
    return best


def _today_position_exists(
    desk: SellerDesk, today: date, strategy_type: str = SHORT_PREMIUM_TYPE
) -> bool:
    return any(
        is_strangle_position(p, strategy_type) and p.entered_at.astimezone(_IST).date() == today
        for p in desk.positions.values()
    )


def _alert_kw(strategy_type: str) -> dict[str, str]:
    """Extra _alert() kwargs: the daily strategy keeps its original call shape, the expiry strangle names itself."""
    return {} if strategy_type == SHORT_PREMIUM_TYPE else {"strategy_type": strategy_type}


_LAST_SKIP: dict[str, tuple[date, str]] = {}


class _SkipRecorder(logging.Filter):
    """Remember each strategy's latest '<strategy_type> ... skipped reason=...' line (they all share that
    shape in run_entry) so the missed-entry alert can name the real reason instead of 'see logs'."""

    def filter(self, record: logging.LogRecord) -> bool:
        head, sep, rest = record.getMessage().partition(" skipped reason=")
        if sep:
            _LAST_SKIP[head.split(" ")[0]] = (datetime.now(_IST).date(), rest)
        return True


_LOG.addFilter(_SkipRecorder())


def _alert(
    desk: SellerDesk,
    *,
    is_paper: bool,
    reason: str,
    strategy_type: str = SHORT_PREMIUM_TYPE,
    title: str = "",
) -> None:
    if strategy_type == SHORT_PREMIUM2_TYPE:
        symbol = str(_settings.short_premium2().get("underlying", "SENSEX")).upper()
    elif strategy_type in INSTANCE_TYPES:
        symbol = str(_settings.instance_block(strategy_type).get("underlying", "NIFTY")).upper()
    else:
        symbol = "NIFTY"
    try:
        notify(
            EventKind.STRATEGY_ERROR,
            is_paper=is_paper,
            symbol=symbol,
            segment=Segment.OPTIONS,
            strategy=strategy_type,
            reason=reason,
            title=title,
        )
    except Exception:  # noqa: BLE001 -- notify() must never break the trade path
        pass


def size_lots(
    cfg: ShortPremiumCfg, income_1lot: list[OptionLeg], equity_key: str | None = None
) -> tuple[int, str]:
    """Lots to trade, derived from the PERCENTAGE budget so it scales with equity -- no rupee constants.

    config/capital.json options.max_loss_per_day_per_strategy (% of live equity) is this strategy's own
    daily kill. The all-legs-stopped loss (sl_defined_max_loss) of ``lots`` lots must fit within
    ``risk_fraction_of_daily_cap`` of it, else a normal double stop would trip the kill and force-close the
    rest of the day. ``lots`` > 0 in the config overrides (fixed count, still capped by max_lots);
    returns (0, reason) when not even one lot fits (refused, never silently resized).
    ``equity_key`` (system.per_broker_equity, a live entry): that broker's own equity; unknown
    refuses the entry."""
    if cfg.lots > 0:
        return min(cfg.lots, cfg.max_lots), f"fixed lots={cfg.lots}"
    from src.risk.budget import get_budget, get_current_equity  # noqa: PLC0415

    equity = get_current_equity() if equity_key is None else get_current_equity(equity_key)
    if equity_key is not None and equity <= 0:
        return 0, f"broker equity unknown for {equity_key}"
    cap = get_budget().options.max_loss_per_day_for(cfg.registry_name, equity)
    if cap <= 0:
        return 1, "no per-strategy daily cap configured -> 1 lot"
    per_lot = sl_defined_max_loss(income_1lot, cfg) / max(income_1lot[0].lots, 1)
    if per_lot <= 0:
        return 0, "degenerate per-lot risk"
    n = int(cfg.risk_fraction_of_daily_cap * cap // per_lot)
    detail = f"{cfg.risk_fraction_of_daily_cap:g} x daily cap Rs{cap:.0f} / Rs{per_lot:.0f} per lot = {n}"
    return (min(n, cfg.max_lots), detail) if n >= 1 else (0, "capital too small: " + detail)


# Operator rule earlier: budget never refuses or force-closes a short-premium trade that is running as
# designed. Its daily-loss cap is floored at this x its own planned worst loss (the 25% covers stop slippage,
# measured on live fills), so the breaker only fires when a stop FAILS and losses run past the plan.
DESIGNED_LOSS_CAP_BUFFER = 1.25


def designed_worst_loss(cfg: ShortPremiumCfg, lots: int, sl_max_loss: float) -> float:
    """Rupees this trade loses if it exits exactly at its own stop: the Total-MTM stop x lots when that is on,
    else every short leg stopped at its trigger (``sl_max_loss``). Frozen into meta["designed_max_loss"].
    """
    if cfg.mtm_stop_loss_per_lot > 0:
        return cfg.mtm_stop_loss_per_lot * lots
    return sl_max_loss


def mtm_cap_refusal(cfg: ShortPremiumCfg, lots: int, equity_key: str | None = None) -> str | None:
    """Why ``lots`` must NOT be traded under a Total-MTM stop, or None. earlier the daily cap is
    floored at DESIGNED_LOSS_CAP_BUFFER x the MTM stop (seller_desk.sweep_strategy_daily_loss), so the cap
    can no longer cut the position before its tested stop; the only refusal left is a live broker whose
    equity is unknown (fail closed)."""
    if cfg.mtm_stop_loss_per_lot <= 0 or equity_key is None:
        return None
    from src.risk.budget import get_current_equity  # noqa: PLC0415

    if get_current_equity(equity_key) <= 0:
        return f"equity unknown for {equity_key}"
    return None


def mtm_meta(cfg: ShortPremiumCfg, lots: int) -> dict[str, float] | None:
    """The per-lot rupee exits x ``lots``, frozen into position.meta["mtm"] at entry; None when all off."""
    vals = {
        "target": cfg.mtm_target_per_lot,
        "stop_loss": cfg.mtm_stop_loss_per_lot,
        "lock_trigger": cfg.lock_trigger_per_lot,
        "lock_profit": cfg.lock_profit_per_lot,
        "trail_step": cfg.trail_step_per_lot,
        "trail_profit": cfg.trail_profit_per_lot,
    }
    if not any(vals.values()):
        return None
    return {k: v * lots for k, v in vals.items()} | {"lots": lots}


async def _fetch_chain(
    desk: SellerDesk, underlying: str, today: date, *, expiry_only: bool = False
) -> OptionChain | None:
    """The chain to trade: TODAY's expiry when today is an expiry day, else the nearest one.

    fetch_tier1() cannot be trusted on an expiry day: Kite stamps expiry as a bare date (00:00), so the
    chain builder's rule (expiry - now).days >= 0 is false at 10:30 on the expiry itself and it hands back
    NEXT week's chain (found by the paper-day run, earlier). The tested strategy trades the nearest
    weekly INCLUDING expiry day (26% of days), so ask for today's expiry first -- fetch_for_expiry returns
    None when today is not an expiry."""
    fetcher = desk._chain_fetcher
    try:
        chain = await fetcher.fetch_for_expiry(underlying, today)
    except (
        Exception
    ) as exc:  # noqa: BLE001 -- fall back to the nearest-expiry chain, never abort the entry
        _LOG.warning("options_short_premium_expiry_chain_failed err=%s", exc)
        chain = None
    if (
        chain is not None or expiry_only
    ):  # expiry-only: no chain for today means today is not an expiry
        return chain
    return await fetcher.fetch_tier1(underlying)


def _loss_gate_lots(
    desk: SellerDesk,
    crm: Any,
    crm_ctx: Any,
    cfg: ShortPremiumCfg,
    underlying: str,
    probe: tuple[list[OptionLeg], list[OptionLeg]],
    lots: int,
    size_note: str,
    *,
    regime: str,
    vix: float | None,
) -> tuple[int, str]:
    """Operator rule earlier: a loss-triggered CRM gate (daily options loss, drawdown, loss streak...) cuts
    a same-day option to the 2-lot minimum instead of refusing it. Ask CRM (no LLM, no decision write) at the
    planned size; when it approves fewer lots (>= seller_desk.MIN_LOTS), trade that many. Anything else is
    left to the real CRM check further down, which refuses with its own reason."""
    from src.options.seller_crm_adapter import build_seller_crm_signal  # noqa: PLC0415
    from src.options.seller_desk import MIN_LOTS, _net_premium  # noqa: PLC0415

    pre = getattr(crm, "precheck_without_llm", None)
    if pre is None or lots <= MIN_LOTS:
        return lots, size_note
    per_lot_loss = sl_defined_max_loss(probe[1], cfg)
    sig = build_seller_crm_signal(
        signal_id="SIZE-PROBE",
        underlying=underlying,
        strategy_type=cfg.strategy_type,
        lots=lots,
        max_loss=per_lot_loss * lots,
        max_profit=_net_premium(*probe) * lots,
        regime=regime,
        vix=vix if vix is not None else 15.0,
        registry_name=cfg.registry_name,
    )
    sig.strategy_name = cfg.registry_name
    desk._stamp_open_strategies(crm_ctx)
    d = pre(sig, crm_ctx)
    if d.approved and MIN_LOTS <= d.final_quantity < lots:
        reasons = "; ".join(r.reason for r in d.gate_results if r.decision == "MODIFY")
        _LOG.warning(
            "%s underlying=%s loss_gate_cut lots %d->%d (%s)",
            cfg.strategy_type,
            underlying,
            lots,
            d.final_quantity,
            reasons,
        )
        return (
            d.final_quantity,
            f"{size_note}; loss-gate cut {lots}->{d.final_quantity} ({reasons})",
        )
    return lots, size_note


# Premiums move between the margin quote and the order (live entries only).
_LIVE_MARGIN_BUFFER_PCT = 2.0


def margin_to_place(margin: Any, protection: list[OptionLeg], *, is_paper: bool) -> float:
    """Free margin needed to actually get the orders through.

    Naked shorts are placed one by one, so the broker asks for the figure BEFORE netting: the
    netted figure can pass and the second leg still be refused. With wings, which are bought first,
    the netted figure applies.
    """
    if is_paper:
        return float(margin.total_margin)
    need = float(margin.total_margin)
    if not protection and margin.initial_margin:
        need = max(need, float(margin.initial_margin))
    return need * (1 + _LIVE_MARGIN_BUFFER_PCT / 100)


async def run_entry(
    desk: SellerDesk,
    cfg: ShortPremiumCfg,
    underlying: str,
    *,
    today: date,
    now: datetime,
    available_margin: float,
    regime: str,
    vix: float | None,
    crm: Any,
    crm_ctx: Any,
) -> OpenPosition | None:
    """One entry attempt. Returns the opened position or None (every skip is logged)."""
    from src.options.seller_crm_adapter import build_seller_crm_signal  # noqa: PLC0415
    from src.options.seller_desk import _net_premium  # noqa: PLC0415

    name, tag = cfg.registry_name, f"{cfg.strategy_type} underlying={underlying}"
    attempts_attr, entered_attr, _ = _state_attrs(cfg.strategy_type)
    if crm is None or crm_ctx is None:
        _LOG.warning("%s skipped reason=crm_unavailable (fail-closed)", tag)
        return None
    if today.weekday() in cfg.skip_weekdays:
        _LOG.info("%s skipped reason=skip_weekday weekday=%s", tag, today.strftime("%a"))
        return None
    if not in_entry_window(now, cfg):
        return None
    mode_paper = desk.strategy_is_paper(name, crm_ctx)
    if not mode_paper and desk.live_route_rejection(name, crm_ctx):
        return None
    route_broker = desk.strategy_broker(name, mode_paper, crm_ctx)
    executor = desk._executor_for(mode_paper, route_broker)
    if executor is None:
        _LOG.error(
            "%s skipped reason=mode_not_wired mode=%s", tag, "paper" if mode_paper else "live"
        )
        return None
    if _today_position_exists(desk, today, cfg.strategy_type):
        return None
    if desk._repo is not None:
        try:
            if await desk._repo.has_position_opened_on(
                strategy_type=cfg.strategy_type, is_paper=mode_paper, day=today
            ):
                _LOG.info("%s skipped reason=already_traded_today", tag)
                return None
        except Exception as exc:  # noqa: BLE001 -- unknown history = do not risk a duplicate entry
            _LOG.error("%s skipped reason=history_check_failed err=%s (fail-closed)", tag, exc)
            return None
    attempts = getattr(desk, attempts_attr).get(today, 0)
    if attempts >= _MAX_ENTRY_ATTEMPTS:
        return None
    # ONLY the real safety breakers apply -- no open-position / trade-count / exposure / slot caps.
    # earlier operator rule: the all-options daily breaker cuts this strategy to the 2-lot minimum instead
    # of skipping it (applied after sizing below); margin-cushion and gap blocks still refuse.
    breaker_on = desk._entries_halted_by_mode.get(mode_paper) == today
    blocked = desk.entries_blocked_reason(
        today, available_margin, mode_paper, breaker_cuts_size=True
    )
    if blocked is not None:
        _LOG.warning("%s skipped reason=entries_blocked detail=%s", tag, blocked)
        return None
    halted = desk.strategy_halted_reason(name, today, mode_paper)
    if halted is not None:
        _LOG.warning("%s skipped reason=%s", tag, halted)
        return None
    book_stop = _book_exit.entries_blocked(mode_paper, today)
    if book_stop is not None:
        _LOG.warning("%s skipped reason=options_daily_book_profit_exit detail=%s", tag, book_stop)
        return None
    if cfg.respect_event_blackout:
        blackout = await desk._event_calendar.selling_blocked(underlying, now)
        if blackout.blocked:
            _LOG.info("%s skipped reason=event_blackout detail=%s", tag, blackout.reason)
            return None
    chain = await _fetch_chain(desk, underlying, today, expiry_only=cfg.expiry_only)
    if chain is None:
        _LOG.info(
            "%s skipped reason=%s",
            tag,
            "not_expiry_day" if cfg.expiry_only else "no_chain_data",
        )
        return None
    if (
        not cfg.expiry_only
    ):  # expiry-day ATM IV is inflated; it must not feed the desk's shared IV state
        desk._observe_chain(underlying, chain, today)
    getattr(desk, attempts_attr)[today] = attempts + 1
    why: list[str] = []
    live_chain: OptionChain = chain  # narrowed above; a closure loses mypy's narrowing

    def _build(n_lots: int) -> tuple[list[OptionLeg], list[OptionLeg]] | None:
        built = build_short_premium_legs(
            live_chain,
            n_lots,
            ce_offset=cfg.ce_offset,
            pe_offset=cfg.pe_offset,
            wing_points=cfg.wing_points,
            min_oi=cfg.min_oi,
            min_volume=cfg.min_volume,
            max_spread_pct=cfg.max_spread_pct,
            max_spread_points=cfg.max_spread_points,
            why=why,
        )
        if built is None:
            return None
        # Every position of this engine is flat by its same-day exit_time, so it goes as MIS:
        # same F&O margin as NRML, plus the broker's own square-off if our exit never happens.
        protection, income = built
        return (
            [replace(leg, product="INTRADAY") for leg in protection],
            [replace(leg, product="INTRADAY") for leg in income],
        )

    probe = _build(1)
    if probe is None:
        _LOG.info("%s skipped reason=structure_build_failed detail=%s", tag, "; ".join(why) or "?")
        return None
    lots, size_note = size_lots(cfg, probe[1], desk._equity_key(mode_paper, route_broker))
    if lots < 1:
        _LOG.warning("%s skipped reason=sizing_refused detail=%s", tag, size_note)
        return None
    if breaker_on:
        from src.options.seller_desk import MIN_LOTS  # noqa: PLC0415

        if lots > MIN_LOTS:
            _LOG.warning("%s all_options_daily_breaker_on lots %d->%d", tag, lots, MIN_LOTS)
            size_note += f"; all-options daily breaker on: cut {lots}->{MIN_LOTS}"
            lots = MIN_LOTS
    lots, size_note = _loss_gate_lots(
        desk, crm, crm_ctx, cfg, underlying, probe, lots, size_note, regime=regime, vix=vix
    )
    built = _build(lots)
    if built is None:
        _LOG.info("%s skipped reason=structure_build_failed detail=%s", tag, "; ".join(why) or "?")
        return None
    protection, income = built
    thin = (
        [leg.tradingsymbol for leg in income if leg.premium < cfg.min_leg_premium]
        if cfg.min_leg_premium > 0
        else []
    )
    if thin:
        _LOG.info("%s skipped reason=leg_premium_below_min legs=%s", tag, thin)
        return None
    net_premium = _net_premium(protection, income)
    max_loss = sl_defined_max_loss(income, cfg)
    if net_premium <= 0.0 or max_loss <= 0.0:
        _LOG.info(
            "%s skipped reason=degenerate_economics credit=%.0f max_loss=%.0f",
            tag,
            net_premium,
            max_loss,
        )
        return None
    signal_id = f"SELLER-{uuid.uuid4().hex[:10].upper()}"
    try:
        margin = await executor.get_order_margin_for_structure(
            protection, income, f"{signal_id}-SIZING"
        )
    except Exception as exc:  # noqa: BLE001 -- never size/enter on a fake margin number
        _LOG.error("%s skipped reason=margin_fetch_failed err=%s", tag, exc)
        return None
    # Not enough free margin for the planned lots (e.g. 5 lots needing more margin than is free): step
    # down to the largest count that fits, fixed OR auto lots (operator decision), down to 1 lot
    # (operator: a smaller trade beats an order the broker refuses).
    sized_lots = lots
    need = margin_to_place(margin, protection, is_paper=mode_paper)
    while need > available_margin and lots > 1:
        lots = max(1, min(lots - 1, int(lots * available_margin / need)))
        built = _build(lots)
        if built is None:
            _LOG.info(
                "%s skipped reason=structure_build_failed detail=%s", tag, "; ".join(why) or "?"
            )
            return None
        protection, income = built
        net_premium = _net_premium(protection, income)
        max_loss = sl_defined_max_loss(income, cfg)
        try:
            margin = await executor.get_order_margin_for_structure(
                protection, income, f"{signal_id}-SIZING"
            )
        except Exception as exc:  # noqa: BLE001 -- never size/enter on a fake margin number
            _LOG.error("%s skipped reason=margin_fetch_failed err=%s", tag, exc)
            return None
        need = margin_to_place(margin, protection, is_paper=mode_paper)
    if lots != sized_lots:
        size_note += (
            f"; margin-fit {sized_lots}->{lots} lots (free margin Rs{available_margin:.0f})"
        )
    if margin.total_margin <= 0.0 or margin.total_margin < max_loss:
        _LOG.error(
            "%s skipped reason=implausible_margin real=%.0f sl_max_loss=%.0f",
            tag,
            margin.total_margin,
            max_loss,
        )
        return None
    if need > available_margin:
        _LOG.warning(
            "%s skipped reason=insufficient_margin need=%.0f have=%.0f",
            tag,
            need,
            available_margin,
        )
        return None
    cap_refusal = mtm_cap_refusal(cfg, lots, desk._equity_key(mode_paper, route_broker))
    if cap_refusal is not None:
        _LOG.warning("%s skipped reason=mtm_sl_above_daily_cap detail=%s", tag, cap_refusal)
        _alert(
            desk,
            is_paper=mode_paper,
            reason=f"entry refused: {cap_refusal}",
            **_alert_kw(cfg.strategy_type),
        )
        return None
    _LOG.info(
        "%s candidate mode=%s lots=%d (%s) atm_ce=%g atm_pe=%g wings=%g credit=%.0f "
        "sl_max_loss=%.0f margin=%.0f vix=%s",
        tag,
        "paper" if mode_paper else "live",
        lots,
        size_note,
        income[1].strike,
        income[0].strike,
        cfg.wing_points,
        net_premium,
        max_loss,
        margin.total_margin,
        vix,
    )
    crm_signal = build_seller_crm_signal(
        signal_id=signal_id,
        underlying=underlying,
        strategy_type=cfg.strategy_type,
        lots=lots,
        max_loss=max_loss,
        max_profit=net_premium,
        regime=regime,
        vix=vix if vix is not None else 15.0,
        registry_name=name,
    )
    crm_signal.strategy_name = name
    if not desk._crm_precheck(crm, crm_signal, crm_ctx, lots, underlying):
        return None
    if not await desk._g9_review(
        crm_signal,
        crm_ctx,
        underlying=underlying,
        strategy_type=cfg.strategy_type,
        regime=regime,
        max_loss=max_loss,
        max_profit=net_premium,
        lots=lots,
        vix=vix,
    ):
        return None
    desk._stamp_open_strategies(crm_ctx)
    decision = crm.evaluate(crm_signal, crm_ctx)
    from src.risk.gate_log import log_gate_decisions  # noqa: PLC0415

    log_gate_decisions(crm_signal, decision)
    if not decision.approved or decision.final_quantity < lots:
        _LOG.info(
            "%s skipped reason=crm gate=%s detail=%s",
            tag,
            decision.blocking_gate,
            decision.blocking_reason,
        )
        return None
    # Last step before any order: free margin as it is NOW (the sizing above used the value read when
    # the cycle started). Not enough -> send nothing; the next attempt sizes the lots afresh.
    fetch_free = None if mode_paper else getattr(executor, "free_margin", None)
    if fetch_free is not None:
        try:
            free_now = await fetch_free()
        except Exception as exc:  # noqa: BLE001 -- never send on an unknown margin
            _LOG.error("%s skipped reason=margin_fetch_failed err=%s", tag, exc)
            return None
        if need > free_now:
            _LOG.warning(
                "%s skipped reason=insufficient_margin need=%.0f have=%.0f -- no order sent",
                tag,
                need,
                free_now,
            )
            return None
    _hint(executor, {leg.tradingsymbol: leg.premium for leg in protection + income})
    position = await desk._execute_and_record(
        underlying=underlying,
        strategy_type=cfg.strategy_type,
        protection_legs=protection,
        income_legs=income,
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
        broker=route_broker,
    )
    if position is None:
        return None
    setattr(desk, entered_attr, today)
    position.meta = {
        "sl_pct": {"CE": cfg.sl_pct_ce, "PE": cfg.sl_pct_pe},
        "exit_time": f"{cfg.exit_time:%H:%M}",
        "target_pct": cfg.target_pct,
        "ce_offset": cfg.ce_offset,
        "pe_offset": cfg.pe_offset,
        "wing_points": cfg.wing_points,
    }
    frozen_mtm = mtm_meta(cfg, lots)
    if frozen_mtm is not None:
        position.meta["mtm"] = frozen_mtm
    position.meta["designed_max_loss"] = designed_worst_loss(cfg, lots, max_loss)
    await _persist_meta(desk, position)  # SL%/exit time frozen at entry, before anything slow
    if not crm_ctx.llm_gate_required.get(name, False) and cfg.llm_shadow:
        # Background task: the LLM call can take up to 30s and this coroutine is the same one
        # that polls the per-leg stops every few seconds -- it must never wait for the LLM.
        task = asyncio.create_task(
            _shadow_and_persist(
                desk, crm_signal, position, underlying, regime, max_loss, net_premium, lots, vix
            )
        )
        desk._short_premium_bg.add(task)
        task.add_done_callback(desk._short_premium_bg.discard)
    return position


async def _shadow_and_persist(
    desk: SellerDesk,
    crm_signal: Any,
    position: OpenPosition,
    underlying: str,
    regime: str,
    max_loss: float,
    max_profit: float,
    lots: int,
    vix: float | None,
) -> None:
    await _shadow_verdict(
        desk, crm_signal, position, underlying, regime, max_loss, max_profit, lots, vix
    )
    if "llm_shadow" in position.meta:
        await _persist_meta(desk, position)


async def _shadow_verdict(
    desk: SellerDesk,
    crm_signal: Any,
    position: OpenPosition,
    underlying: str,
    regime: str,
    max_loss: float,
    max_profit: float,
    lots: int,
    vix: float | None,
) -> None:
    """LLM gate off -> still ask the LLM once AFTER the order (never delays/blocks entry) and keep its
    verdict on the position, so paper trades can later be bucketed 'LLM would have vetoed' vs not.
    """
    try:
        verdict = await desk._g9_shadow(
            crm_signal,
            underlying=underlying,
            regime=regime,
            max_loss=max_loss,
            max_profit=max_profit,
            lots=lots,
            vix=vix,
        )
    except Exception as exc:  # noqa: BLE001 -- shadow must never affect a live position
        _LOG.warning("options_intraday_short_premium_shadow_failed err=%s", exc)
        return
    if verdict:
        position.meta["llm_shadow"] = verdict


async def _persist_meta(desk: SellerDesk, position: OpenPosition) -> None:
    if desk._repo is None:
        return
    try:
        await desk._repo.set_legs_meta(position.position_id, position.meta)
    except Exception as exc:  # noqa: BLE001 -- in-memory meta still holds; SL falls back to config
        _LOG.error(
            "options_intraday_short_premium_meta_persist_failed id=%s err=%s",
            position.position_id,
            exc,
        )


async def _close_one_leg(
    desk: SellerDesk,
    pos: OpenPosition,
    leg: OptionLeg,
    ltp: float | None,
    now: datetime,
    reason: str,
    trigger: float | None,
) -> bool:
    """Close ONE leg. The mechanics (record the exit, persist, realised-P&L Telegram alert) live in
    SellerDesk.close_single_leg so every strategy gets them; this only alerts when the broker call fails
    (the leg stays open and is retried next tick)."""
    ok = await desk.close_single_leg(pos, leg, ltp=ltp, now=now, reason=reason, trigger=trigger)
    if not ok:
        _alert(
            desk,
            is_paper=desk._pos_is_paper(pos),
            reason=f"close failed {leg.tradingsymbol} (will retry)",
            **_alert_kw(pos.strategy_type),
        )
    return ok


async def _check_target(
    desk: SellerDesk,
    pos: OpenPosition,
    prices: dict[str, float],
    now: datetime,
    cfg: ShortPremiumCfg | None,
) -> None:
    """Profit target, as a pure percentage. While every leg is open: total P&L vs ``target_pct`` % of the net
    credit received. Once a leg has been closed (per-leg stop) the original target is unreachable -- the
    stopped leg's loss alone can exceed what the remaining leg can still earn -- so it ADJUSTS to the
    legs still open: their live P&L vs ``target_pct`` % of THEIR entry premium. Off when 0. Skipped for a
    tick that has no price for an open leg (a blind mark must not trigger a profit exit)."""
    pct = float(pos.meta.get("target_pct", cfg.target_pct if cfg else 0.0))
    open_legs = pos.income_legs + pos.protection_legs
    if pct <= 0 or not open_legs:
        return
    if any(leg.tradingsymbol not in prices for leg in open_legs):
        return
    pnl = desk._unrealized_pnl(pos, prices)
    if pos.closed_legs:
        pnl -= (
            pos.closed_pnl
        )  # booked loss/profit of the closed legs is not part of the remaining target
        base = open_legs_credit(open_legs)
    else:
        base = abs(pos.entry_premium)
    target = pct / 100.0 * base
    if pnl < target:
        return
    reason = f"SHORT_PREMIUM_TARGET pnl={pnl:.0f} >= {target:.0f}"
    _LOG.warning("options_short_premium_target_hit id=%s %s", pos.position_id, reason)
    for leg in list(pos.income_legs + pos.protection_legs):  # shorts first, wings last
        await _close_one_leg(desk, pos, leg, prices.get(leg.tradingsymbol), now, reason, None)


def _net_if_closed(desk: SellerDesk, pos: OpenPosition, prices: dict[str, float]) -> float | None:
    """survivor_exit.net_if_closed with the position's own rate card (same choice as its booked charges).
    None on any fault: this estimate runs before a leg's stop is checked and must never block it."""
    try:
        from src.risk.real_pnl import active_broker  # noqa: PLC0415

        is_paper = desk._pos_is_paper(pos)
        own = pos.exec_broker if pos.exec_broker and not is_paper else None
        return _survivor.net_if_closed(pos, prices, own or active_broker(for_paper=is_paper))
    except Exception as exc:  # noqa: BLE001 -- no estimate = no breakeven exit, stops carry on
        _LOG.error("short_premium_net_estimate_failed id=%s err=%s", pos.position_id, exc)
        return None


async def _ratchet_leg(
    desk: SellerDesk,
    pos: OpenPosition,
    leg: OptionLeg,
    ltp: float,
    now: datetime,
    prices: dict[str, float],
    stop: float,
    mode: str,
) -> bool:
    """Survivor at/above its ratchet stop: close it ("on") or note it once ("record"). True when closed."""
    if ltp < stop:
        return False
    if mode == "record":
        if _survivor.record(
            pos,
            "ratchet",
            now,
            leg=leg.tradingsymbol,
            ltp=ltp,
            net=_net_if_closed(desk, pos, prices),
        ):
            await _persist_meta(desk, pos)
        return False
    reason = f"SHORT_PREMIUM_SL_RATCHET low={_survivor.leg_low(pos, leg):.2f}"
    if not await _close_one_leg(desk, pos, leg, ltp, now, reason, stop):
        return False
    pos.meta.get("smart_sl", {}).get("armed", {}).pop(leg.tradingsymbol, None)
    await _persist_meta(desk, pos)
    return True


async def _check_breakeven(
    desk: SellerDesk,
    pos: OpenPosition,
    prices: dict[str, float],
    now: datetime,
    cfg: ShortPremiumCfg | None,
) -> None:
    """After the first stop: close what is left once the position is back to zero after all charges."""
    if cfg is None or cfg.survivor_breakeven == "off" or not _first_leg_stopped(pos):
        return
    if not pos.income_legs:
        return
    net = _net_if_closed(desk, pos, prices)
    if net is None or net < 0:
        return
    if cfg.survivor_breakeven == "record":
        if _survivor.record(pos, "breakeven", now, leg=None, ltp=None, net=net):
            await _persist_meta(desk, pos)
        return
    reason = f"SHORT_PREMIUM_BREAKEVEN net={net:.0f} after charges"
    _LOG.warning("options_short_premium_breakeven_exit id=%s %s", pos.position_id, reason)
    for leg in list(pos.income_legs + pos.protection_legs):  # shorts first, wings last
        await _close_one_leg(desk, pos, leg, prices.get(leg.tradingsymbol), now, reason, None)


def trail_floor(mtm_cfg: dict[str, Any], peak: float) -> float | None:
    """Lock & Trail floor for a peak Total MTM, or None while not armed (peak below lock_trigger).
    floor = lock_profit + floor((peak - lock_trigger) / trail_step) x trail_profit (trail_step 0 = lock only).
    """
    trigger = float(mtm_cfg.get("lock_trigger", 0))
    if trigger <= 0 or peak < trigger:
        return None
    floor = float(mtm_cfg.get("lock_profit", 0))
    step = float(mtm_cfg.get("trail_step", 0))
    if step > 0:
        # tiny epsilon: 2000.0 - 1500.0 over 500.0 must count as one full step despite float noise
        floor += math.floor((peak - trigger) / step + 1e-9) * float(mtm_cfg.get("trail_profit", 0))
    return floor


async def _check_mtm_exits(
    desk: SellerDesk, pos: OpenPosition, prices: dict[str, float], now: datetime
) -> None:
    """Position-level rupee exits frozen at entry in meta["mtm"] (already x lots): Total-MTM stop loss,
    Total-MTM target, then Lock & Trail. No-op for positions without meta["mtm"] (every other strategy).
    Skipped on a tick missing a price for an open leg -- a blind mark must not trigger an exit."""
    m = pos.meta.get("mtm")
    open_legs = pos.income_legs + pos.protection_legs
    if not m or not open_legs or any(leg.tradingsymbol not in prices for leg in open_legs):
        return
    mtm = desk._unrealized_pnl(pos, prices)  # includes closed legs' realised P&L = Total MTM
    sl, tgt = float(m.get("stop_loss", 0)), float(m.get("target", 0))
    reason: str | None = None
    if sl > 0 and mtm <= -sl:
        reason = f"SHORT_PREMIUM_MTM_SL mtm={mtm:.0f} <= -{sl:.0f}"
    elif tgt > 0 and mtm >= tgt:
        reason = f"SHORT_PREMIUM_MTM_TARGET mtm={mtm:.0f} >= {tgt:.0f}"
    else:
        had_peak = "_mtm_peak" in pos.meta
        prev_peak = float(pos.meta.get("_mtm_peak", mtm))
        old_floor = trail_floor(m, prev_peak) if had_peak else None
        peak = max(prev_peak, mtm)
        pos.meta["_mtm_peak"] = peak
        floor = trail_floor(m, peak)
        if floor is not None and floor != old_floor:
            pos.meta["_mtm_floor"] = floor
            _LOG.info(
                "short_premium_trail_floor id=%s mtm=%.0f peak=%.0f floor=%.0f",
                pos.position_id,
                mtm,
                peak,
                floor,
            )
            # peak/floor survive a restart; written only when the floor rises
            await _persist_meta(desk, pos)
        if floor is not None and mtm <= floor:
            reason = f"SHORT_PREMIUM_TRAIL_LOCK mtm={mtm:.0f} <= floor={floor:.0f} peak={peak:.0f}"
    if reason is None:
        return
    _LOG.warning("options_short_premium_mtm_exit id=%s %s", pos.position_id, reason)
    for leg in list(pos.income_legs + pos.protection_legs):  # shorts first, wings last
        await _close_one_leg(desk, pos, leg, prices.get(leg.tradingsymbol), now, reason, None)


def _first_leg_stopped(pos: OpenPosition) -> bool:
    """True once any short leg of ``pos`` has been closed by its own stop (not by target/time/MTM exits,
    which close every leg; not by the wings' clean-up)."""
    return any(
        str(c.get("reason", "")).startswith("SHORT_PREMIUM_SL")
        and not str(c.get("reason", "")).startswith("SHORT_PREMIUM_SL_WINGS")
        and c.get("direction") == "SELL"
        for c in pos.closed_legs
    )


def _final_close_reason(reasons: set[str]) -> str:
    """Position-level close reason from its legs' reasons (time exit wins, then the MTM exits, then target)."""
    for prefixes, label in (
        (("SHORT_PREMIUM_TIME", "SHORT_PREMIUM_STALE"), "SHORT_PREMIUM_TIME_EXIT"),
        (("SHORT_PREMIUM_MTM_SL",), "SHORT_PREMIUM_MTM_SL"),
        (("SHORT_PREMIUM_MTM_TARGET",), "SHORT_PREMIUM_MTM_TARGET"),
        (("SHORT_PREMIUM_TRAIL_LOCK",), "SHORT_PREMIUM_TRAIL_LOCK"),
        ((_book_exit.CLOSE_REASON,), _book_exit.CLOSE_REASON),
        (("SHORT_PREMIUM_TARGET",), "SHORT_PREMIUM_TARGET"),
        (("SHORT_PREMIUM_BREAKEVEN",), "SHORT_PREMIUM_BREAKEVEN"),
    ):
        if any(r.startswith(prefixes) for r in reasons):
            return label
    return "SHORT_PREMIUM_ALL_LEGS_STOPPED"


# Hypothesis J (docs/hypotheses/J_short_premium_combined_trail_lock.md): frozen BEFORE any data, so
# constants and not config -- tuning them would turn a pre-registered test into a curve fit.
_TRAIL_ARM_PCT = 30.0
_TRAIL_STEP_PCT = 15.0


async def _trail_lock_shadow(
    desk: SellerDesk, pos: OpenPosition, prices: dict[str, float], now: datetime
) -> None:
    """SHADOW ONLY -- never closes a leg. Combined-MTM trailing lock: arms when total P&L (open + closed
    legs) reaches _TRAIL_ARM_PCT % of the net credit; the floor (peak - _TRAIL_STEP_PCT % of credit) only
    rises; the first armed tick at/below the floor is recorded once in meta["trail_lock_shadow"]."""
    if "trail_lock_shadow" in pos.meta:
        return
    open_legs = pos.income_legs + pos.protection_legs
    if not open_legs or any(leg.tradingsymbol not in prices for leg in open_legs):
        return
    credit = abs(pos.entry_premium)
    if credit <= 0:
        return
    total = desk._unrealized_pnl(pos, prices)
    peak = max(float(pos.meta.get("_trail_peak", total)), total)
    pos.meta["_trail_peak"] = peak
    if peak < _TRAIL_ARM_PCT / 100.0 * credit:
        return
    floor = peak - _TRAIL_STEP_PCT / 100.0 * credit
    if total > floor:
        return
    pos.meta["trail_lock_shadow"] = {
        "at": now.isoformat(),
        "total": round(total, 2),
        "peak": round(peak, 2),
        "floor": round(floor, 2),
        "credit": round(credit, 2),
    }
    _LOG.info(
        "short_premium_trail_lock_shadow id=%s total=%.0f peak=%.0f floor=%.0f credit=%.0f",
        pos.position_id,
        total,
        peak,
        floor,
        credit,
    )
    await _persist_meta(desk, pos)


async def _smart_sl_leg(
    desk: SellerDesk,
    pos: OpenPosition,
    leg: OptionLeg,
    ltp: float,
    now: datetime,
    sl: float,
    trigger: float,
    cfg: ShortPremiumCfg,
) -> None:
    """Confirmed stop for one short leg. Hard stop (sl x hard_multiple) closes at once; a touch of the
    soft stop arms the leg and it closes only if still at/above the stop ``smart_sl_confirm_seconds``
    after the arm; a tick back below disarms it (logged as a legacy stop avoided). The arm time lives in
    pos.meta and is persisted on every change, so a restart neither resets nor loses it."""
    state = pos.meta.setdefault("smart_sl", {"armed": {}, "avoided": []})
    armed: dict[str, str] = state.setdefault("armed", {})
    sym = leg.tradingsymbol
    hard_pct = sl * cfg.smart_sl_hard_multiple
    hard = stop_trigger(leg.premium, hard_pct)
    confirm_hard = cfg.smart_sl_hard_confirm_seconds > 0
    if confirm_hard:
        cap_pct = sl * cfg.smart_sl_cap_multiple
        cap = stop_trigger(leg.premium, cap_pct)
        hard_armed: dict[str, str] = state.setdefault("hard_armed", {})
        if ltp >= cap:
            hard_armed.pop(sym, None)
            armed.pop(sym, None)
            await _close_one_leg(
                desk, pos, leg, ltp, now, f"SHORT_PREMIUM_SL cap {cap_pct:g}%", cap
            )
            await _persist_meta(desk, pos)
            return
        if ltp >= hard:
            if sym not in hard_armed:
                hard_armed[sym] = now.isoformat()
                _LOG.info(
                    "short_premium_smart_sl_hard_armed id=%s leg=%s ltp=%.2f hard=%.2f cap=%.2f",
                    pos.position_id,
                    sym,
                    ltp,
                    hard,
                    cap,
                )
                await _persist_meta(desk, pos)
                return
            held = (now - datetime.fromisoformat(hard_armed[sym])).total_seconds()
            if held >= cfg.smart_sl_hard_confirm_seconds:
                reason = f"SHORT_PREMIUM_SL hard {hard_pct:g}% confirmed {held:.0f}s"
                if await _close_one_leg(desk, pos, leg, ltp, now, reason, hard):
                    hard_armed.pop(sym, None)
                    armed.pop(sym, None)
                    await _persist_meta(desk, pos)
            return
        if sym in hard_armed:  # fell back under the hard level: it is a plain soft-stop case again
            hard_armed.pop(sym)
            await _persist_meta(desk, pos)
    elif ltp >= hard:
        armed.pop(sym, None)
        await _close_one_leg(desk, pos, leg, ltp, now, f"SHORT_PREMIUM_SL hard {hard_pct:g}%", hard)
        await _persist_meta(desk, pos)
        return
    if ltp >= trigger:
        if sym not in armed:
            armed[sym] = now.isoformat()
            _LOG.info(
                "short_premium_smart_sl_armed id=%s leg=%s ltp=%.2f stop=%.2f hard=%.2f",
                pos.position_id,
                sym,
                ltp,
                trigger,
                hard,
            )
            await _persist_meta(desk, pos)
            return
        held = (now - datetime.fromisoformat(armed[sym])).total_seconds()
        if held >= cfg.smart_sl_confirm_seconds:
            reason = f"SHORT_PREMIUM_SL {sl:g}% confirmed {held:.0f}s"
            # a failed close keeps the arm, so the retry on the next tick does not wait again
            if await _close_one_leg(desk, pos, leg, ltp, now, reason, trigger):
                armed.pop(sym)
                await _persist_meta(desk, pos)
        return
    if sym in armed:  # came back below the stop: the old first-touch stop would have exited here
        since = armed.pop(sym)
        state.setdefault("avoided", []).append(
            {
                "leg": sym,
                "armed_at": since,
                "disarmed_at": now.isoformat(),
                "ltp": round(ltp, 2),
                "stop": round(trigger, 2),
            }
        )
        _LOG.info(
            "short_premium_smart_sl_disarmed id=%s leg=%s ltp=%.2f stop=%.2f armed_at=%s",
            pos.position_id,
            sym,
            ltp,
            trigger,
            since,
        )
        await _persist_meta(desk, pos)


def _resting_stop(
    cfg: ShortPremiumCfg, leg: OptionLeg, sl: float, at_cost: bool
) -> tuple[float, str]:
    """(trigger, close reason) the exchange holds for a short leg: cost after the first stop
    (sl_to_cost), else smart_sl's INSTANT level (cap when the hard stop is confirmed, else hard),
    else the plain first-touch stop."""
    if at_cost:
        return leg.premium, "SHORT_PREMIUM_SL_COST after first stop"
    if cfg.smart_sl:
        mult = (
            cfg.smart_sl_cap_multiple
            if cfg.smart_sl_hard_confirm_seconds > 0
            else cfg.smart_sl_hard_multiple
        )
        return stop_trigger(leg.premium, sl * mult), f"SHORT_PREMIUM_SL hard {sl * mult:g}%"
    return stop_trigger(leg.premium, sl), f"SHORT_PREMIUM_SL {sl:g}%"


async def manage(
    desk: SellerDesk,
    today: date,
    now: datetime,
    prices: dict[str, float],
    cfg: ShortPremiumCfg | None,
    strategy_type: str = SHORT_PREMIUM_TYPE,
) -> None:
    """Per-leg stops + time exit for every open position of ``strategy_type`` run by this engine (also with the
    strategy disabled: an open position is always managed to its exit)."""
    for pos in [p for p in desk.positions.values() if is_strangle_position(p, strategy_type)]:
        exit_str = str(pos.meta.get("exit_time") or (f"{cfg.exit_time:%H:%M}" if cfg else "15:01"))
        exit_dt = datetime.combine(today, _hhmm(exit_str, "exit_time"), tzinfo=_IST)
        stale = pos.entered_at.astimezone(_IST).date() < today
        if stale or now >= exit_dt:
            why = "SHORT_PREMIUM_STALE_CLOSE" if stale else f"SHORT_PREMIUM_TIME_EXIT {exit_str}"
            for leg in list(pos.income_legs + pos.protection_legs):
                await _close_one_leg(desk, pos, leg, prices.get(leg.tradingsymbol), now, why, None)
        else:
            sl_map = pos.meta.get("sl_pct") or {}
            missing = 0
            survivor = _first_leg_stopped(pos)
            at_cost = cfg is not None and cfg.sl_to_cost_after_first_stop and survivor
            ratchet_mode = cfg.survivor_ratchet if cfg is not None else "off"
            if at_cost and "sl_to_cost" not in pos.meta:
                pos.meta["sl_to_cost"] = {
                    "moved_at": now.isoformat(),
                    "legs": {lg.tradingsymbol: lg.premium for lg in pos.income_legs},
                }
                _LOG.info(
                    "short_premium_sl_moved_to_cost id=%s legs=%s",
                    pos.position_id,
                    pos.meta["sl_to_cost"]["legs"],
                )
                await _persist_meta(desk, pos)
            for leg in list(pos.income_legs):
                ltp = prices.get(leg.tradingsymbol)
                default_sl = sl_pct_for(cfg, leg.instrument_type) if cfg else 23.0
                sl = float(sl_map.get(leg.instrument_type, default_sl))
                trigger = stop_trigger(leg.premium, sl)
                ratchet: float | None = None
                if ratchet_mode != "off":
                    if ltp is not None and _survivor.track_low(pos, leg, ltp):
                        await _persist_meta(desk, pos)
                    if survivor:
                        ratchet = _survivor.ratchet_stop(
                            leg.premium, _survivor.leg_low(pos, leg), sl
                        )
                if cfg is not None and _xstop.wanted(desk, pos, cfg):
                    async with desk._pos_lock(pos.position_id):
                        stopped = await _xstop.poll_stop(desk, pos, leg, now)
                        if not stopped and leg in pos.income_legs:  # the rescue may have closed it
                            rest, why = _resting_stop(cfg, leg, sl, at_cost)
                            if ratchet is not None and ratchet_mode == "on" and ratchet < rest:
                                row = _xstop.live_stop(pos, leg.tradingsymbol)
                                rest = _survivor.resting_trigger(
                                    float(row["trigger"]) if row else None, ratchet
                                )
                                why = "SHORT_PREMIUM_SL_RATCHET"
                            await _xstop.ensure_stop(desk, pos, leg, rest, cfg, now, why)
                    if stopped or leg not in pos.income_legs:
                        continue  # closed at the exchange / by the rescue; after-stop logic sees it
                    if ltp is not None:
                        _xstop.mark_near(pos, leg.tradingsymbol, ltp, now)
                if ltp is None:
                    missing += 1
                    continue
                if (
                    ratchet is not None
                    and (ratchet_mode == "record" or not at_cost or ratchet < leg.premium)
                    and await _ratchet_leg(desk, pos, leg, ltp, now, prices, ratchet, ratchet_mode)
                ):
                    continue
                if at_cost:
                    if ltp >= leg.premium and await _close_one_leg(
                        desk,
                        pos,
                        leg,
                        ltp,
                        now,
                        "SHORT_PREMIUM_SL_COST after first stop",
                        leg.premium,
                    ):
                        pos.meta.get("smart_sl", {}).get("armed", {}).pop(leg.tradingsymbol, None)
                        await _persist_meta(desk, pos)
                elif cfg is not None and cfg.smart_sl:
                    await _smart_sl_leg(desk, pos, leg, ltp, now, sl, trigger, cfg)
                elif ltp >= trigger:
                    await _close_one_leg(
                        desk, pos, leg, ltp, now, f"SHORT_PREMIUM_SL {sl:g}%", trigger
                    )
            await _check_mtm_exits(desk, pos, prices, now)
            await _check_breakeven(desk, pos, prices, now, cfg)
            await _check_target(desk, pos, prices, now, cfg)
            if strategy_type == SHORT_PREMIUM_TYPE:
                try:
                    await _trail_lock_shadow(desk, pos, prices, now)
                except Exception as exc:  # noqa: BLE001 -- a shadow must never affect the position
                    _LOG.warning("short_premium_trail_lock_shadow_failed err=%s", exc)
            if not pos.income_legs:  # every short is out: the protective wings have no job left
                for leg in list(pos.protection_legs):
                    await _close_one_leg(
                        desk,
                        pos,
                        leg,
                        prices.get(leg.tradingsymbol),
                        now,
                        "SHORT_PREMIUM_SL_WINGS",
                        None,
                    )
            desk._short_premium_missing[pos.position_id] = (
                desk._short_premium_missing.get(pos.position_id, 0) + 1 if missing else 0
            )
            if desk._short_premium_missing.get(pos.position_id, 0) == _MISSING_LTP_ALERT_TICKS:
                _alert(
                    desk,
                    is_paper=desk._pos_is_paper(pos),
                    reason=f"no LTP for {missing} leg(s) for {_MISSING_LTP_ALERT_TICKS} ticks -- stops are blind",
                    **_alert_kw(strategy_type),
                )
        if not pos.income_legs and not pos.protection_legs and pos.position_id in desk.positions:
            reasons = {c.get("reason", "") for c in pos.closed_legs}
            await desk._close_position(pos.position_id, reason=_final_close_reason(reasons))
    # an exit that could not complete past the strategy's time keeps retrying every tick; escalate once
    late = datetime.combine(today, dtime(15, 10), tzinfo=_IST)
    if now >= late:
        for pos in [p for p in desk.positions.values() if is_strangle_position(p, strategy_type)]:
            if desk._short_premium_late_alert.get(pos.position_id) is None:
                desk._short_premium_late_alert[pos.position_id] = True
                _alert(
                    desk,
                    is_paper=desk._pos_is_paper(pos),
                    reason="position still open after 15:10 -- guardian backstop at 15:15",
                    **_alert_kw(strategy_type),
                )


def _hint(executor: Any, prices: dict[str, float]) -> None:
    """Give a PAPER executor the prices a decision was just made on (no Kite round trip); no-op otherwise."""
    fn = getattr(executor, "hint_prices", None)
    if callable(fn):
        fn(prices)


async def _ltp(broker: Any, symbols: list[str]) -> dict[str, float]:
    """Price read on the time-critical lane when the broker offers one (Kite/paper), else plain get_ltp."""
    fn = getattr(broker, "priority_ltp", None) or broker.get_ltp
    return await fn(symbols)  # type: ignore[no-any-return]


async def tick(shared: dict[str, Any], now: datetime) -> None:
    """One loop iteration for each strategy this engine runs: the daily short premium, its second instance and
    the expiry-day strangle. One failing must not stop the others."""
    try:
        seller = shared.get("seller_options")
        if seller and seller.get("desk") is not None:
            await _book_exit.prepare(seller["desk"], now)  # restart-safe live-exit entry block
    except Exception as exc:  # noqa: BLE001 -- never block the engine
        _LOG.warning("options_daily_book_exit_prepare_failed err=%s", exc)
    try:
        await _kill_switch_tick(shared, now)  # closes + entry block BEFORE any entry this tick
    except Exception as exc:  # noqa: BLE001 -- never block the engine
        _LOG.warning("options_kill_switch_tick_failed err=%s", exc)
    for strategy_type, cfg in (
        (SHORT_PREMIUM_TYPE, load_cfg()),
        (SHORT_PREMIUM2_TYPE, load_cfg2()),
        *((t, load_instance_cfg(t)) for t in INSTANCE_TYPES),
        (EXPIRY_STRANGLE_TYPE, load_expiry_cfg()),
    ):
        try:
            await _tick_one(shared, now, strategy_type, cfg)
        except Exception as exc:  # noqa: BLE001 -- isolate the two strategies from each other
            _LOG.warning("%s_tick_failed err=%s", strategy_type, exc)
    try:
        await _book_exit_check(shared, now)
    except Exception as exc:  # noqa: BLE001 -- the book exit must never break the engine
        _LOG.warning("options_daily_book_exit_failed err=%s", exc)


async def _kill_switch_tick(shared: dict[str, Any], now: datetime) -> None:
    """OPTIONS KILL SWITCH (src/options/options_kill_switch.py) over every desk position, paper and live."""
    seller = shared.get("seller_options")
    desk = seller.get("desk") if seller else None
    if desk is None:
        return
    await _kill_switch.refresh(getattr(desk, "_repo", None), now.date())

    def _notify(is_paper: bool, reason: str) -> None:
        _alert(desk, is_paper=is_paper, reason=reason, title="OPTIONS KILL SWITCH")

    await _kill_switch.process(desk, now, _notify)


_BOOK_TYPES = [SHORT_PREMIUM_TYPE, SHORT_PREMIUM2_TYPE, *INSTANCE_TYPES, EXPIRY_STRANGLE_TYPE]


def _is_book_position(pos: Any) -> bool:
    return any(is_strangle_position(pos, t) for t in _BOOK_TYPES)


async def _book_exit_check(shared: dict[str, Any], now: datetime) -> None:
    """options_daily_book_profit_exit (src/options/options_daily_book_exit.py) over every engine position."""
    seller = shared.get("seller_options")
    desk = seller.get("desk") if seller else None
    broker = shared.get("broker")
    if desk is None or broker is None:
        return

    async def _close(d: Any, pos: Any, leg: Any, ltp: float | None, at: datetime, why: str) -> None:
        await _close_one_leg(d, pos, leg, ltp, at, why, None)

    def _notify(is_paper: bool, reason: str) -> None:
        _alert(desk, is_paper=is_paper, reason=reason, title="OPTIONS DAILY BOOK PROFIT EXIT")

    await _book_exit.check(
        desk,
        now,
        book_types=_BOOK_TYPES,
        is_book_position=_is_book_position,
        ltp=lambda syms: _ltp(broker, syms),
        close_leg=_close,
        alert=_notify,
    )


_TELEMETRY_DIR = Path("data") / "research" / "leg_telemetry"
_TELEMETRY_COLS = (
    "ts", "strategy", "position_id", "leg", "entry_premium", "ltp", "bid", "ask", "spot",
    "soft_armed", "hard_armed",
)  # fmt: skip


async def _log_telemetry(
    broker: Any,
    strategy_type: str,
    held: list[Any],
    prices: dict[str, float],
    now: datetime,
    cfg: ShortPremiumCfg,
) -> None:
    """One CSV row per open short leg: the real data (spot, bid/ask) the stop-loss research needs and the
    bar replay lacked. Called AFTER the stops were evaluated this tick. ONE batched quote call (all legs +
    spot) -- the old per-leg get_depth + spot LTP made 3+ queued Kite quote calls per tick and timed out on
    almost every tick (few rows written, many timeouts)."""

    async def _rows() -> list[list[Any]]:
        spot_sym = index_spot_quote_symbol(cfg.underlying)
        legs = [(pos, leg) for pos in held for leg in pos.income_legs]
        quotes = await broker.get_option_quotes([leg.tradingsymbol for _, leg in legs] + [spot_sym])
        spot_q = quotes.get(spot_sym)
        spot = spot_q.ltp if spot_q is not None else None
        out: list[list[Any]] = []
        for pos, leg in legs:
            st = pos.meta.get("smart_sl") or {}
            sym = leg.tradingsymbol
            q = quotes.get(sym)
            bid = q.bid if q is not None and q.bid else None
            ask = q.ask if q is not None and q.ask else None
            out.append([
                now.isoformat(timespec="seconds"), strategy_type, pos.position_id, sym,
                leg.premium, prices.get(sym), bid, ask, spot,
                int(sym in (st.get("armed") or {})), int(sym in (st.get("hard_armed") or {})),
            ])  # fmt: skip
        return out

    try:
        rows = await asyncio.wait_for(_rows(), timeout=_TELEMETRY_TIMEOUT_S)
        if not rows:
            return
        _TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
        f = _TELEMETRY_DIR / f"{now.date().isoformat()}.csv"
        new = not f.exists()
        with f.open("a", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(_TELEMETRY_COLS)
            w.writerows(rows)
    except Exception as exc:  # noqa: BLE001 -- telemetry must never affect trading
        _LOG.warning("short_premium_telemetry_failed err=%r", exc)


_TELEMETRY_TIMEOUT_S = 8.0
_telemetry_tasks: dict[str, asyncio.Task[None]] = {}


def _spawn_telemetry(*args: Any) -> None:
    """Run _log_telemetry in the background so the 10 s stop-loss tick never waits on it; at most one in
    flight per strategy (a slow quote skips the next sample instead of piling up)."""
    strategy_type = args[1]
    running = _telemetry_tasks.get(strategy_type)
    if running is not None and not running.done():
        return
    _telemetry_tasks[strategy_type] = asyncio.create_task(_log_telemetry(*args))


async def _tick_one(
    shared: dict[str, Any], now: datetime, strategy_type: str, cfg: ShortPremiumCfg | None
) -> None:
    """Manage open positions of ``strategy_type``, then (inside the entry window) try to enter."""
    from src.market.calendar import is_trading_day  # noqa: PLC0415

    seller = shared.get("seller_options")
    desk = seller.get("desk") if seller else None
    broker = shared.get("broker")
    if desk is None or broker is None:
        return
    today = now.date()
    held = [p for p in desk.positions.values() if is_strangle_position(p, strategy_type)]
    # No exit orders while F&O is shut: the quotes are frozen and nothing would fill.
    if held and is_trading_day(today) and _sessions.is_regular_session(now, "nse_fo"):
        syms = [leg.tradingsymbol for p in held for leg in p.protection_legs + p.income_legs]
        prices = await _ltp(broker, syms) if syms else {}
        await manage(desk, today, now, prices, cfg, strategy_type)
        if cfg is not None and cfg.leg_telemetry:
            _spawn_telemetry(broker, strategy_type, held, prices, now, cfg)
    if cfg is None or not is_trading_day(today) or not in_entry_window(now, cfg):
        await _maybe_report_missed(desk, cfg, today, now)
        return
    crm_ctx = shared.get("crm_ctx")
    if crm_ctx is not None and not crm_ctx.segment_master_switch.get("options", True):
        return
    if crm_ctx is not None and (
        (crm_ctx.segment_autonomy_mode.get("options") or "autonomous") == "manual"
        or crm_ctx.segment_shadow_mode.get("options", False)
    ):
        return
    reg = shared.get("strategy_registry")
    if reg is None or reg.get(cfg.registry_name) is None:
        _LOG.warning(
            "%s skipped reason=not_in_strategy_registry name=%s",
            cfg.strategy_type,
            cfg.registry_name,
        )
        return
    from src.orchestrator import _hosted_margin  # noqa: PLC0415

    underlying = f"{index_spot_quote_symbol(cfg.underlying).split(':')[0]}:{cfg.underlying}"
    vix_map = await _ltp(broker, ["NSE:INDIA VIX"])
    vix = next(iter(vix_map.values()), None) if vix_map else None
    margin = await _hosted_margin(
        shared, desk, broker, desk.strategy_is_paper(cfg.registry_name, crm_ctx)
    )
    await run_entry(
        desk,
        cfg,
        underlying,
        today=today,
        now=now,
        available_margin=margin,
        regime=desk._last_regime.get(underlying) or "UNDEFINED",
        vix=vix,
        crm=shared.get("crm"),
        crm_ctx=crm_ctx,
    )


async def _maybe_report_missed(
    desk: SellerDesk, cfg: ShortPremiumCfg | None, today: date, now: datetime
) -> None:
    """Once per day, right after the grace window closes with NO entry today: say so loudly. A position
    that was entered and has already closed (quick target / double stop) is NOT a miss -- checked via the
    in-memory entry flag, else the DB (restart safe). An expiry-only strategy has nothing to miss on a day with no
    expiry, so it reports only when an entry attempt was actually made (a chain for today's expiry existed).
    """
    if cfg is None or today.weekday() in cfg.skip_weekdays:
        return
    attempts_attr, entered_attr, missed_attr = _state_attrs(cfg.strategy_type)
    if getattr(desk, missed_attr) == today:
        return
    if cfg.expiry_only and not getattr(desk, attempts_attr).get(today):
        return
    end = datetime.combine(today, cfg.entry_time, tzinfo=_IST) + timedelta(
        minutes=cfg.entry_grace_minutes
    )
    if now < end or now > end + timedelta(minutes=30):
        return
    from src.market.calendar import is_trading_day  # noqa: PLC0415

    if not is_trading_day(today):
        return
    if getattr(desk, entered_attr) == today or _today_position_exists(
        desk, today, cfg.strategy_type
    ):
        return
    if desk._repo is not None:
        try:
            if await desk._repo.has_position_opened_on(
                strategy_type=cfg.strategy_type,
                is_paper=desk.strategy_is_paper(cfg.registry_name, None),
                day=today,
            ):
                setattr(desk, entered_attr, today)
                return
        except (
            Exception
        ) as exc:  # noqa: BLE001 -- unknown: do not cry wolf, the skip reason is in the logs
            _LOG.warning("options_short_premium_missed_check_failed err=%s", exc)
            return
    setattr(desk, missed_attr, today)
    _LOG.error(
        "%s_missed_entry date=%s -- no position was opened inside the window",
        cfg.strategy_type,
        today,
    )
    last = _LAST_SKIP.get(cfg.strategy_type)
    why = last[1] if last and last[0] == today else "no entry attempt was logged (see logs)"
    _alert(
        desk,
        is_paper=True,
        reason=f"No entry today inside {cfg.entry_time:%H:%M}+{cfg.entry_grace_minutes}m. Last skip: {why}",
        title="NO ENTRY",
        **_alert_kw(cfg.strategy_type),
    )
