"""options_trend_call_buyer -- PAPER option BUYING on index trend bursts, hosted inside SellerDesk.

Rules (frozen, the design notes addenda 6-9, "V3"): on the index's 5-minute candles,
when ONE completed candle has Supertrend(10, 3) up AND RSI(14, Wilder) > 70 AND close > R1 (classic pivot of the
previous day: 2P - L) AND close > the upper Bollinger band (20, 2 sd), buy the CALL of the nearest expiry (expiry day
included) whose premium is nearest ``premium_pct`` % of that close, about a minute after the candle closes. Exit
about a minute after the first later candle whose Supertrend is no longer up, or at ``exit_time``. Candles that
start after ``last_signal_bar`` neither enter nor exit, and no entry is made on a candle after ``last_entry_bar``
(14:20: CRM G3 takes no same-day options entry after 14:30; the tested entries after 14:30 earned Rs +4,220 in 8 years). One position per index at a time; a new entry is allowed
after an exit. No target, no stop: the loss is capped at the premium paid. Puts are NOT traded (failed on unseen data).

Evidence: NIFTY + BANKNIFTY + SENSEX calls 2019-2026 Rs +17.6 lakh at 2 lots, t 3.3, every year positive, worst day
Rs -66,714, losing days 55%. PAPER ONLY: ``_enter`` refuses a live route whatever the registry says.

Runs from its own fast loop (orchestrator ``_options_trend_call_buyer_loop``) so a slow candle fetch can never
delay the short-premium engine's stops. Every value is read from options_settings.json
``options_trading.options_trend_call_buyer`` each tick (no restart).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from src.market import sessions as _sessions
from src.options import seller_settings as _settings
from src.options.nfo_chain import index_spot_quote_symbol
from src.options.structure_builder import leg_from_chain_row

if TYPE_CHECKING:
    from src.options.nfo_chain import OptionChain
    from src.options.seller_desk import OpenPosition, SellerDesk

BUYER_TYPE = "options_trend_call_buyer"
_IST = ZoneInfo("Asia/Kolkata")
_LOG = logging.getLogger("options.trend_call_buyer")
_BAR = timedelta(minutes=5)
# A tick later than this after its candle closed does not act on that candle (the edge is in the first minutes).
_LATE_AFTER = timedelta(minutes=4)
_last_bar: dict[str, pd.Timestamp] = {}  # underlying -> newest candle already decided on (entries)
_summarised: dict[str, date] = {}  # underlying -> day its after-close summary line was written
_entries: dict[tuple[str, date], int] = {}  # (underlying, day) -> calls bought this process


def day_summary(name: str, sig: pd.DataFrame, cfg: BuyerCfg, day: date, entries: int) -> str:
    """One line per index after the close: candles checked, signals, buys, and the closest miss (the candle
    inside the entry window that met the most of the four conditions, and what it lacked)."""
    d = sig[sig.index.normalize() == pd.Timestamp(day)]
    win = d[d.index.time <= cfg.last_entry_bar]
    head = f"{BUYER_TYPE} day_summary underlying={name} day={day} candles={len(d)} signals={int(win.buy.sum())} entries={entries}"
    if win.empty:
        return head + " closest=none (no candle in the entry window)"
    ok = pd.DataFrame(
        {"Supertrend up": win.up, f"RSI>{cfg.rsi_above:g}": win.rsi > cfg.rsi_above, "close>R1": win.close > win.r1,
         "close>upper band": win.close > win.band}
    )  # fmt: skip
    met = ok.sum(axis=1)
    best = met[met == met.max()].index[-1]
    r = win.loc[best]
    missing = ",".join(c for c in ok.columns if not ok.loc[best, c]) or "none"
    return (
        head + f" closest={best:%H:%M} met={int(met.max())}/4 missing={missing} rsi={r.rsi:.1f}"
        f" close={r.close:.2f} r1={r.r1:.2f} band={r.band:.2f} max_rsi={win.rsi.max():.1f} day_high_close={win.close.max():.2f}"
    )


@dataclass(frozen=True)
class BuyerCfg:
    registry_name: str
    underlyings: tuple[str, ...]
    lots: int
    premium_pct: float
    st_period: int
    st_mult: float
    rsi_period: int
    rsi_above: float
    bb_period: int
    bb_sd: float
    last_signal_bar: dtime
    last_entry_bar: dtime
    exit_time: dtime
    act_delay_seconds: float
    history_days: int
    max_spread_pct: float
    poll_seconds: float


def parse_cfg(block: dict[str, Any]) -> BuyerCfg | None:
    """None when the block is missing or disabled. A bad value raises (logged by the caller, no entry)."""
    if not block or not block.get("enabled", False):
        return None

    def hhmm(key: str, default: str) -> dtime:
        return datetime.strptime(str(block.get(key, default)), "%H:%M").time()

    lots = int(block.get("lots", 2))
    if lots < 2:
        raise ValueError(
            "lots must be >= 2 (operator rule: every options strategy trades at least 2 lots)"
        )
    return BuyerCfg(
        registry_name=str(block.get("registry_name", BUYER_TYPE)),
        underlyings=tuple(
            str(u).upper() for u in block.get("underlyings", ["NIFTY", "BANKNIFTY", "SENSEX"])
        ),
        lots=lots,
        premium_pct=float(block.get("premium_pct", 1.0)),
        st_period=int(block.get("supertrend_period", 10)),
        st_mult=float(block.get("supertrend_multiplier", 3.0)),
        rsi_period=int(block.get("rsi_period", 14)),
        rsi_above=float(block.get("rsi_above", 70.0)),
        bb_period=int(block.get("bollinger_period", 20)),
        bb_sd=float(block.get("bollinger_sd", 2.0)),
        last_signal_bar=hhmm("last_signal_bar", "15:05"),
        last_entry_bar=hhmm("last_entry_bar", "14:20"),
        exit_time=hhmm("exit_time", "15:16"),
        act_delay_seconds=float(block.get("act_delay_seconds", 60)),
        history_days=int(block.get("history_days", 12)),
        max_spread_pct=float(block.get("max_spread_pct", 5.0)),
        poll_seconds=float(block.get("poll_seconds", 10)),
    )


def load_cfg() -> BuyerCfg | None:
    return parse_cfg(_settings.instance_block(BUYER_TYPE))


def signals(bars: pd.DataFrame, cfg: BuyerCfg) -> pd.DataFrame:
    """Completed 5-minute candles (index = candle START, tz-naive IST) -> columns close, up (Supertrend up),
    buy (all four conditions). Same arithmetic as a research script"""
    h, lo, c = bars["high"], bars["low"], bars["close"]
    pc = c.shift()
    tr = pd.concat([h - lo, (h - pc).abs(), (lo - pc).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / cfg.st_period, adjust=False).mean()
    mid = (h + lo) / 2
    ub = (mid + cfg.st_mult * atr).to_numpy().copy()
    lb = (mid - cfg.st_mult * atr).to_numpy().copy()
    cl = c.to_numpy()
    st = np.ones(len(bars))
    for i in range(1, len(bars)):
        if cl[i - 1] <= ub[i - 1]:
            ub[i] = min(ub[i], ub[i - 1])
        if cl[i - 1] >= lb[i - 1]:
            lb[i] = max(lb[i], lb[i - 1])
        st[i] = 1 if cl[i] > ub[i - 1] else -1 if cl[i] < lb[i - 1] else st[i - 1]
    d = c.diff()
    a = 1 / cfg.rsi_period
    rs = (
        d.clip(lower=0).ewm(alpha=a, adjust=False).mean()
        / (-d.clip(upper=0)).ewm(alpha=a, adjust=False).mean()
    )
    rsi = 100 - 100 / (1 + rs)
    ma, sd = c.rolling(cfg.bb_period).mean(), c.rolling(cfg.bb_period).std(ddof=0)
    day = bars.index.normalize()
    prev = bars.groupby(day).agg(h=("high", "max"), l=("low", "min"), c=("close", "last")).shift()
    r1 = (2 * (prev.h + prev.l + prev.c) / 3 - prev.l).reindex(day).to_numpy()
    up = st > 0
    band = (ma + cfg.bb_sd * sd).to_numpy()
    rsi_v = rsi.to_numpy()
    buy = up & (rsi_v > cfg.rsi_above) & (cl > r1) & (cl > band)
    return pd.DataFrame(
        {"close": cl, "up": up, "buy": buy, "rsi": rsi_v, "r1": r1, "band": band}, index=bars.index
    )


def completed(raw: pd.DataFrame, now: datetime) -> pd.DataFrame:
    """Broker candles -> completed candles only, indexed by tz-naive IST start time. Drops the forming one."""
    if raw is None or raw.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close"])
    ts = pd.to_datetime(raw["date"]) if "date" in raw.columns else pd.to_datetime(raw.index)
    ts = pd.DatetimeIndex(ts)
    ts = ts.tz_convert(_IST).tz_localize(None) if ts.tz is not None else ts
    out = pd.DataFrame(
        raw[["open", "high", "low", "close"]].to_numpy(dtype=float),
        index=ts,
        columns=["open", "high", "low", "close"],
    )
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out[out.index + _BAR <= pd.Timestamp(now.astimezone(_IST).replace(tzinfo=None))]


def pick_call(chain: OptionChain, target: float, max_spread_pct: float) -> Any | None:
    """Chain row whose CALL mid is nearest ``target`` rupees; None when no call is two-sided and tight enough."""
    rows = []
    for r in chain.strikes:
        q = r.call
        if q is None or q.bid <= 0 or q.ask <= 0 or not r.call_symbol:
            continue
        if (q.ask - q.bid) / q.ask * 100 > max_spread_pct:
            continue
        rows.append(r)
    return min(rows, key=lambda r: abs(r.call.mid - target)) if rows else None  # type: ignore[union-attr]


def _mine(desk: SellerDesk, underlying: str | None = None) -> list[OpenPosition]:
    return [
        p
        for p in desk.positions.values()
        if p.strategy_type == BUYER_TYPE and (underlying is None or p.underlying == underlying)
    ]


async def _close(
    desk: SellerDesk, pos: OpenPosition, prices: dict[str, float], now: datetime, why: str
) -> None:
    for leg in list(pos.protection_legs + pos.income_legs):
        ok = await desk.close_single_leg(
            pos, leg, ltp=prices.get(leg.tradingsymbol), now=now, reason=why, trigger=None
        )
        if not ok:
            _LOG.error(
                "%s close_failed id=%s leg=%s (retry next tick)",
                BUYER_TYPE,
                pos.position_id,
                leg.tradingsymbol,
            )
    if not pos.protection_legs and not pos.income_legs and pos.position_id in desk.positions:
        await desk._close_position(pos.position_id, reason=why)


def exit_reason(
    pos: OpenPosition, sig: pd.DataFrame | None, now: datetime, cfg: BuyerCfg | None
) -> str | None:
    """Why ``pos`` must close now, or None. Time and staleness need no candles; the trend exit does."""
    now_ist = now.astimezone(_IST)
    if pos.entered_at.astimezone(_IST).date() < now_ist.date():
        return "TREND_CALL_STALE_CLOSE"
    exit_str = str(pos.meta.get("exit_time") or (f"{cfg.exit_time:%H:%M}" if cfg else "15:16"))
    if now_ist.time() >= datetime.strptime(exit_str, "%H:%M").time():
        return f"TREND_CALL_TIME_EXIT {exit_str}"
    entry_bar = pos.meta.get("entry_bar")
    if sig is None or sig.empty or not entry_bar:
        return None
    last_bar = str(
        pos.meta.get("last_signal_bar") or (f"{cfg.last_signal_bar:%H:%M}" if cfg else "15:05")
    )
    later = sig[(sig.index > pd.Timestamp(entry_bar)) & (sig.index.strftime("%H:%M") <= last_bar)]
    flipped = later[~later.up]
    if flipped.empty:
        return None
    delay = timedelta(seconds=float(pos.meta.get("act_delay_seconds", 60)))
    if now_ist.replace(tzinfo=None) < flipped.index[0] + _BAR + delay:
        return None
    return f"TREND_CALL_SUPERTREND_FLIP {flipped.index[0]:%H:%M}"


async def _candles(broker: Any, name: str, cfg: BuyerCfg, now: datetime) -> pd.DataFrame | None:
    try:
        raw = await broker.get_ohlcv(index_spot_quote_symbol(name), "5minute", cfg.history_days)
    except Exception as exc:  # noqa: BLE001 -- no candles = no decision this tick, never a guess
        _LOG.warning("%s candles_failed underlying=%s err=%s", BUYER_TYPE, name, exc)
        return None
    bars = completed(raw, now)
    return signals(bars, cfg) if len(bars) > cfg.bb_period + 1 else None


async def tick(shared: dict[str, Any], now: datetime) -> None:
    """Manage open positions (also with the strategy disabled), then look for new entries."""
    from src.market.calendar import is_trading_day  # noqa: PLC0415
    from src.options.short_premium import _ltp  # noqa: PLC0415

    seller = shared.get("seller_options")
    desk = seller.get("desk") if seller else None
    broker = shared.get("broker")
    if desk is None or broker is None:
        return
    today = now.astimezone(_IST).date()
    if not is_trading_day(today) or not _sessions.is_regular_session(now, "nse_fo"):
        return
    try:
        cfg = load_cfg()
    except Exception as exc:  # noqa: BLE001 -- bad config: still manage what is open, enter nothing
        _LOG.error("%s bad_config err=%s -- managing open positions only", BUYER_TYPE, exc)
        cfg = None
    names = set(cfg.underlyings if cfg else ())
    names |= {p.underlying.split(":")[-1] for p in _mine(desk)}
    for name in sorted(names):
        try:
            await _tick_underlying(shared, desk, broker, name, cfg, now, today, _ltp)
        except Exception as exc:  # noqa: BLE001 -- one index must never stop the others
            _LOG.warning("%s tick_failed underlying=%s err=%s", BUYER_TYPE, name, exc)


async def _tick_underlying(
    shared: dict[str, Any], desk: SellerDesk, broker: Any, name: str, cfg: BuyerCfg | None,
    now: datetime, today: date, ltp_fn: Any,
) -> None:  # fmt: skip
    underlying = f"{index_spot_quote_symbol(name).split(':')[0]}:{name}"
    held = _mine(desk, underlying)
    sig = await _candles(broker, name, cfg, now) if cfg is not None else None
    for pos in held:  # without candles only the time/stale exits can be judged; nothing is guessed
        why = exit_reason(pos, sig, now, cfg)
        if why:
            syms = [leg.tradingsymbol for leg in pos.protection_legs + pos.income_legs]
            await _close(desk, pos, await ltp_fn(broker, syms) if syms else {}, now, why)
    if (
        cfg is not None and sig is not None and not sig.empty and _summarised.get(underlying) != today
        and now.astimezone(_IST).time() >= cfg.exit_time
    ):  # fmt: skip
        _summarised[underlying] = today
        _LOG.info("%s", day_summary(name, sig, cfg, today, _entries.get((underlying, today), 0)))
    if cfg is None or sig is None or sig.empty or _mine(desk, underlying):
        return
    bar = sig.index[-1]
    if _last_bar.get(underlying) == bar:
        return
    now_naive = now.astimezone(_IST).replace(tzinfo=None)
    act_at = bar + _BAR + timedelta(seconds=cfg.act_delay_seconds)
    if now_naive < act_at:
        return
    _last_bar[underlying] = bar
    if (
        not bool(sig["buy"].iloc[-1])
        or bar.time() > min(cfg.last_signal_bar, cfg.last_entry_bar)
        or bar.date() != today
    ):
        return
    if now_naive > bar + _BAR + _LATE_AFTER:
        _LOG.warning(
            "%s skipped reason=late underlying=%s bar=%s now=%s", BUYER_TYPE, name, bar, now_naive
        )
        return
    if (
        await _enter(shared, desk, cfg, underlying, bar, float(sig["close"].iloc[-1]), now, today)
        is not None
    ):
        _entries[(underlying, today)] = _entries.get((underlying, today), 0) + 1


async def _enter(
    shared: dict[str, Any], desk: SellerDesk, cfg: BuyerCfg, underlying: str, bar: pd.Timestamp,
    close: float, now: datetime, today: date,
) -> OpenPosition | None:  # fmt: skip
    from src.options.seller_crm_adapter import build_seller_crm_signal  # noqa: PLC0415
    from src.options.short_premium import _fetch_chain, _hint  # noqa: PLC0415
    from src.orchestrator import _hosted_margin  # noqa: PLC0415
    from src.risk.gate_log import log_gate_decisions  # noqa: PLC0415

    tag, name = f"{BUYER_TYPE} underlying={underlying} bar={bar:%H:%M}", cfg.registry_name
    crm, crm_ctx, reg = shared.get("crm"), shared.get("crm_ctx"), shared.get("strategy_registry")
    if crm is None or crm_ctx is None:
        _LOG.warning("%s skipped reason=crm_unavailable (fail-closed)", tag)
        return None
    if reg is None or reg.get(name) is None:
        _LOG.warning("%s skipped reason=not_in_strategy_registry name=%s", tag, name)
        return None
    if not crm_ctx.segment_master_switch.get("options", True) or (
        (crm_ctx.segment_autonomy_mode.get("options") or "autonomous") == "manual"
        or crm_ctx.segment_shadow_mode.get("options", False)
    ):
        _LOG.info("%s skipped reason=options_segment_off_or_manual", tag)
        return None
    mode_paper = desk.strategy_is_paper(name, crm_ctx)
    if not mode_paper:
        _LOG.error(
            "%s skipped reason=live_route_refused -- this strategy is paper-only by code", tag
        )
        return None
    route_broker = desk.strategy_broker(name, mode_paper, crm_ctx)
    executor = desk._executor_for(mode_paper, route_broker)
    if executor is None:
        _LOG.error("%s skipped reason=mode_not_wired", tag)
        return None
    broker = shared.get("broker")
    margin_free = await _hosted_margin(shared, desk, broker, mode_paper)
    blocked = desk.entries_blocked_reason(today, margin_free, mode_paper, breaker_cuts_size=True)
    if blocked is not None:
        _LOG.warning("%s skipped reason=entries_blocked detail=%s", tag, blocked)
        return None
    halted = desk.strategy_halted_reason(name, today, mode_paper)
    if halted is not None:
        _LOG.warning("%s skipped reason=%s", tag, halted)
        return None
    chain = await _fetch_chain(desk, underlying, today)
    if chain is None:
        _LOG.info("%s skipped reason=no_chain_data", tag)
        return None
    row = pick_call(chain, close * cfg.premium_pct / 100.0, cfg.max_spread_pct)
    if row is None:
        _LOG.info("%s skipped reason=no_liquid_call", tag)
        return None
    leg = leg_from_chain_row(row, "CE", "BUY", cfg.lots, chain.lot_size)
    if leg is None:
        return None
    # A bought option is paid at the ask; the paper fill uses it (never the mid).
    leg = replace(leg, product="INTRADAY", premium=float(row.call.ask))
    debit = leg.premium * leg.quantity
    signal_id = f"BUYER-{uuid.uuid4().hex[:10].upper()}"
    try:
        margin = await executor.get_order_margin_for_structure([leg], [], f"{signal_id}-SIZING")
    except Exception as exc:  # noqa: BLE001 -- never enter on an unknown margin
        _LOG.error("%s skipped reason=margin_fetch_failed err=%s", tag, exc)
        return None
    # The broker prices a bought option at its last trade, which can sit a little under the ask: the desk's
    # "margin below max loss = parsing bug" guard must not refuse that, but a far-off number is still refused.
    if margin.total_margin < 0.9 * debit:
        _LOG.error(
            "%s skipped reason=implausible_margin real=%.0f debit=%.0f",
            tag,
            margin.total_margin,
            debit,
        )
        return None
    max_loss = min(debit, margin.total_margin)
    if max_loss > margin_free:
        _LOG.warning(
            "%s skipped reason=insufficient_margin need=%.0f have=%.0f", tag, max_loss, margin_free
        )
        return None
    regime = desk._last_regime.get(underlying) or "UNDEFINED"
    crm_signal = build_seller_crm_signal(
        signal_id=signal_id, underlying=underlying, strategy_type=BUYER_TYPE, lots=cfg.lots, max_loss=max_loss,
        max_profit=max_loss * 1.5, regime=regime, vix=15.0, registry_name=name,
    )  # fmt: skip
    crm_signal.strategy_name = name
    if not desk._crm_precheck(crm, crm_signal, crm_ctx, cfg.lots, underlying):
        return None
    if not await desk._g9_review(
        crm_signal, crm_ctx, underlying=underlying, strategy_type=BUYER_TYPE, regime=regime,
        max_loss=max_loss, max_profit=max_loss * 1.5, lots=cfg.lots, vix=None,
    ):  # fmt: skip
        return None
    desk._stamp_open_strategies(crm_ctx)
    decision = crm.evaluate(crm_signal, crm_ctx)
    log_gate_decisions(crm_signal, decision)
    if not decision.approved or decision.final_quantity < cfg.lots:
        _LOG.info(
            "%s skipped reason=crm gate=%s detail=%s",
            tag,
            decision.blocking_gate,
            decision.blocking_reason,
        )
        return None
    _LOG.info(
        "%s candidate lots=%d strike=%g premium=%.2f target=%.2f debit=%.0f expiry=%s",
        tag, cfg.lots, leg.strike, leg.premium, close * cfg.premium_pct / 100.0, debit, chain.expiry.date(),
    )  # fmt: skip
    _hint(executor, {leg.tradingsymbol: leg.premium})
    position = await desk._execute_and_record(
        underlying=underlying, strategy_type=BUYER_TYPE, protection_legs=[leg], income_legs=[], lots=cfg.lots,
        chain=chain, net_premium=-debit, max_loss=max_loss, max_profit=max_loss * 1.5, direction="debit",
        signal_id=signal_id, regime=regime, today=today, now=now, is_paper=True, skip_shared_risk=True,
        broker=route_broker,
    )  # fmt: skip
    if position is None:
        return None
    position.meta = {
        "rule": "v3_trend_call",
        "entry_bar": f"{bar:%Y-%m-%dT%H:%M}",
        "signal_close": close,
        "exit_time": f"{cfg.exit_time:%H:%M}",
        "last_signal_bar": f"{cfg.last_signal_bar:%H:%M}",
        "act_delay_seconds": cfg.act_delay_seconds,
    }
    if desk._repo is not None:
        try:
            await desk._repo.set_legs_meta(position.position_id, position.meta)
        except Exception as exc:  # noqa: BLE001 -- in memory it still holds; after a restart the time exit still applies
            _LOG.error("%s meta_persist_failed id=%s err=%s", BUYER_TYPE, position.position_id, exc)
    return position
