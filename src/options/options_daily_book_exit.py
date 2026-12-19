"""Options daily book profit exit (OPTIONS ONLY) -- config options_trading.options_daily_book_profit_exit.

One "book" per mode (paper / live, never mixed) = every open position of the intraday short-premium engine
(src/options/short_premium.py). Seller desk structures and swing are never part of it.

    book MTM   = sum of open book positions' Total MTM (open legs + already-closed legs)
                 + realised P&L of book positions opened AND closed today (DB)
    base       = PEAK sum of open book positions' entry_margin seen today (closing one strategy never
                 shrinks the target)
    target Rs  = target_pct_of_margin / 100 x base

First touch of the target: mode "shadow" -> log + Telegram only; mode "live" -> close every leg of every book
position and block new entries in that book for the rest of the day. The first touch of each
``shadow_levels_pct`` level is only recorded. A once-a-minute MTM sample is appended to a CSV so the level can
later be chosen from real intraday paths. A book with ``enabled: false`` is skipped before any IO: the system
then behaves exactly as without this module.

State lives in DB table options_daily_book_exit, minute samples in options_daily_book_exit_samples (migration
095; survives a restart; read by the API).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from src.options import book_giveback_lock as _lock
from src.options import seller_settings as _settings
from src.options.paper_slippage import adverse_slippage

_LOG = logging.getLogger("options.daily_book_exit")
CLOSE_REASON = "OPTIONS_DAILY_BOOK_PROFIT_EXIT"
_MODES = ("shadow", "live")
_BOOKED_TTL_S = 60.0


@dataclass(frozen=True)
class BookCfg:
    """One book's switch: ``mode`` is "shadow" or "live"; ``target_pct`` is % of the day's peak margin."""

    mode: str
    target_pct: float


def _book_key(is_paper: bool) -> str:
    return "paper" if is_paper else "live"


_warned: set[str] = set()


def parse_cfg(raw: dict[str, Any]) -> tuple[dict[bool, BookCfg], tuple[float, ...]]:
    """Enabled, valid books keyed by is_paper, plus the shadow levels. An invalid book is treated as
    disabled (warned once) -- a typo must never turn into an unexpected exit."""
    books: dict[bool, BookCfg] = {}
    for is_paper in (True, False):
        blk = raw.get(_book_key(is_paper)) or {}
        if not blk.get("enabled", False):
            continue
        mode = str(blk.get("mode", "shadow")).lower()
        try:
            pct = float(blk.get("target_pct_of_margin", 0))
        except (TypeError, ValueError):
            pct = 0.0
        if mode not in _MODES or not 0 < pct <= 10:
            msg = f"{_book_key(is_paper)} mode={mode} target_pct_of_margin={pct}"
            if msg not in _warned:
                _warned.add(msg)
                _LOG.warning("options_daily_book_exit_invalid_config %s -> book disabled", msg)
            continue
        books[is_paper] = BookCfg(mode=mode, target_pct=pct)
    levels: list[float] = []
    for v in raw.get("shadow_levels_pct") or []:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if 0 < f <= 10:
            levels.append(f)
    return books, tuple(sorted(set(levels)))


def reached_levels(
    samples: list[tuple[datetime, float]], levels: tuple[float, ...], base: float
) -> dict[str, str]:
    """First time today's book MTM reached each level, ALL levels on one margin base (display ladder).

    The recorded touches use the margin deployed at that moment, which grows during the day, so their rupee
    amounts do not form one ladder.
    """
    out: dict[str, str] = {}
    if base <= 0:
        return out
    for pct in levels:
        need = pct / 100.0 * base
        first = next((ts for ts, mtm in samples if mtm >= need), None)
        if first is not None:
            out[f"{pct:g}"] = first.isoformat()
    return out


def amount(pct: float, base: float) -> float:
    """Rupee amount of ``pct`` % of ``base``."""
    return pct / 100.0 * base


# ---------------------------------------------------------------- state (DB table options_daily_book_exit)
_STATE: dict[date, dict[str, Any]] = {}


def _empty_book() -> dict[str, Any]:
    return {"peak_margin": 0.0, "touches": {}, "target_hit": None, "exited": False}


def load_state(day: date) -> dict[str, Any]:
    """Today's in-memory state (filled from the DB by ``ensure_loaded``). Older days are dropped."""
    st = _STATE.get(day)
    if st is None:
        st = {"date": day.isoformat(), "paper": _empty_book(), "live": _empty_book()}
        _STATE.clear()
        _STATE[day] = st
    return st


_loaded: set[date] = set()


async def ensure_loaded(repo: Any, day: date) -> None:
    """Once per day (and after every restart) read today's rows from the DB so a live exit's entry block
    survives a restart. A failed read is retried next tick; until then nothing is cached as loaded."""
    if day in _loaded:
        return
    st = load_state(day)
    if repo is None:
        _loaded.add(day)
        return
    try:
        rows = await repo.load_daily_book_exit(day)
    except Exception as exc:  # noqa: BLE001 -- retried next tick, never crash the engine
        _LOG.warning("options_daily_book_exit_state_read_failed day=%s err=%s", day, exc)
        return
    for k in ("paper", "live"):
        if k in rows:
            st[k].update(rows[k])
    _loaded.clear()
    _loaded.add(day)


async def prepare(desk: Any, now: datetime, raw: dict[str, Any] | None = None) -> None:
    """Load today's state BEFORE any entry is considered this tick (entries_blocked is synchronous).
    No-op (no IO) when no book is enabled."""
    books, _ = parse_cfg(raw if raw is not None else _settings.options_daily_book_profit_exit())
    if books:
        await ensure_loaded(getattr(desk, "_repo", None), now.date())


async def _save_book(repo: Any, day: date, key: str, bs: dict[str, Any]) -> None:
    if repo is None:
        return
    try:
        await repo.save_daily_book_exit(day, key, bs)
    except Exception as exc:  # noqa: BLE001 -- persistence must never affect trading
        _LOG.warning("options_daily_book_exit_state_write_failed book=%s err=%s", key, exc)


def entries_blocked(is_paper: bool, day: date, raw: dict[str, Any] | None = None) -> str | None:
    """Why new intraday options entries of this book are blocked today, or None. Only a book that is
    enabled, in mode "live" and already exited today blocks; switching it off unblocks immediately."""
    books, _ = parse_cfg(raw if raw is not None else _settings.options_daily_book_profit_exit())
    cfg = books.get(is_paper)
    if cfg is None or cfg.mode != "live":
        return None
    bs = load_state(day)[_book_key(is_paper)]
    if not bs.get("exited"):
        return None
    hit = bs.get("target_hit") or {}
    return f"{CLOSE_REASON} book={_book_key(is_paper)} hit at {hit.get('at')} mtm={hit.get('mtm')}"


# ---------------------------------------------------------------- per-tick check
_booked_cache: dict[bool, tuple[float, frozenset[str], float]] = {}
_last_sample_min: dict[bool, str] = {}


async def _booked_today(
    desk: Any,
    book_types: list[str],
    is_paper: bool,
    day: date,
    now: datetime,
    open_ids: frozenset[str],
) -> float:
    """Realised P&L of today's already-closed book positions. Cached 60 s, but re-read the moment the set of
    open positions changes -- a just-closed loser must not vanish from the MTM and fake a profit spike."""
    hit = _booked_cache.get(is_paper)
    ts = now.timestamp()
    if hit is not None and hit[1] == open_ids and ts - hit[0] < _BOOKED_TTL_S:
        return hit[2]
    repo = getattr(desk, "_repo", None)
    val = 0.0
    if repo is not None:
        val = await repo.book_realized_pnl_opened_closed_on(
            strategy_types=book_types, is_paper=is_paper, day=day
        )
    _booked_cache[is_paper] = (ts, open_ids, val)
    return val


async def _append_sample(
    repo: Any, ts: datetime, key: str, mtm: float, base: float, n: int
) -> None:
    if repo is None:
        return
    try:
        await repo.insert_daily_book_exit_sample(
            ts.replace(second=0, microsecond=0), key, mtm, base, n
        )
    except Exception as exc:  # noqa: BLE001 -- research data only
        _LOG.warning("options_daily_book_exit_sample_failed err=%s", exc)


CloseLeg = Callable[[Any, Any, Any, "float | None", datetime, str], Awaitable[Any]]
Alert = Callable[[bool, str], None]
Ltp = Callable[[list[str]], Awaitable[dict[str, float]]]


def _lock_step(
    bs: dict[str, Any],
    key: str,
    mine: list[Any],
    prices: dict[str, float],
    mtm: float,
    base: float,
    now: datetime,
    rules: list[tuple[float, float]],
) -> bool:
    """Profit-lock SHADOW (src/options/book_giveback_lock.py): never orders, log only. True when a rule armed
    or fired."""
    state = bs["touches"].setdefault(_lock.STATE_KEY, {})
    armed_before = set(state.get("armed") or {})
    cost = sum(
        adverse_slippage(prices.get(leg.tradingsymbol, 0.0), stop=True) * leg.quantity
        for p in mine
        for leg in p.income_legs + p.protection_legs
    )
    fired = _lock.step(state, mtm, base, cost, now, rules)
    for k in sorted(set(state.get("armed") or {}) - armed_before):
        _LOG.info(
            "options_daily_book_exit_giveback_armed book=%s rule=%s peak=%.0f base=%.0f",
            key, k, state["peak"], base,
        )  # fmt: skip
    for k in fired:
        f = state["fired"][k]
        arm, gb = k.split("/")
        msg = (
            f"OPTIONS {key.upper()} book profit lock {k} (after {arm}% of margin, give back {gb}%) would lock "
            f"Rs{f['mtm']:,.0f} (peak Rs{f['peak']:,.0f}, exit cost ~Rs{f['exit_cost_est']:,.0f}) at {f['at']} "
            f"-- SHADOW, no orders"
        )
        _LOG.warning("options_daily_book_exit_giveback_fired book=%s %s", key, msg)
    return bool(fired) or set(state.get("armed") or {}) != armed_before


async def check(
    desk: Any,
    now: datetime,
    *,
    book_types: list[str],
    is_book_position: Callable[[Any], bool],
    ltp: Ltp,
    close_leg: CloseLeg,
    alert: Alert,
    raw: dict[str, Any] | None = None,
) -> None:
    """One evaluation of both books. Returns before any IO when no book is enabled."""
    cfg_raw = raw if raw is not None else _settings.options_daily_book_profit_exit()
    books, levels = parse_cfg(cfg_raw)
    if not books:
        return
    lock_rules = _lock.parse_rules(cfg_raw.get("giveback_lock_shadow"))
    day = now.date()
    repo = getattr(desk, "_repo", None)
    await ensure_loaded(repo, day)
    st = load_state(day)
    held = [p for p in desk.positions.values() if is_book_position(p)]
    for is_paper, cfg in books.items():
        mine = [p for p in held if desk._pos_is_paper(p) == is_paper]
        if not mine:
            continue
        key = _book_key(is_paper)
        bs = st[key]
        syms = [leg.tradingsymbol for p in mine for leg in p.income_legs + p.protection_legs]
        prices = await ltp(syms) if syms else {}
        if bs.get("exited") and cfg.mode == "live":
            # exit already decided: keep closing whatever is still open (a failed close retries each tick)
            for p in mine:
                for leg in list(p.income_legs + p.protection_legs):
                    await close_leg(desk, p, leg, prices.get(leg.tradingsymbol), now, CLOSE_REASON)
            continue
        if any(s not in prices for s in syms):
            continue  # a blind mark must never trigger an exit
        changed = False
        margin = sum(float(p.entry_margin or 0.0) for p in mine)
        if margin > float(bs.get("peak_margin") or 0.0):
            bs["peak_margin"] = margin
            changed = True
        base = float(bs["peak_margin"])
        if base <= 0:
            continue
        open_ids = frozenset(p.position_id for p in mine)
        booked = await _booked_today(desk, book_types, is_paper, day, now, open_ids)
        mtm = sum(desk._unrealized_pnl(p, prices) for p in mine) + booked
        hhmmss = f"{now:%H:%M:%S}"
        for pct in levels:
            k = f"{pct:g}"
            if k not in bs["touches"] and mtm >= amount(pct, base):
                bs["touches"][k] = {
                    "at": hhmmss,
                    "mtm": round(mtm, 2),
                    "amount": round(amount(pct, base), 2),
                }
                changed = True
                _LOG.info(
                    "options_daily_book_exit_level_touched book=%s level_pct=%g amount=%.0f mtm=%.0f",
                    key, pct, amount(pct, base), mtm,
                )  # fmt: skip
        if lock_rules and _lock_step(bs, key, mine, prices, mtm, base, now, lock_rules):
            changed = True
        minute = f"{now:%H:%M}"
        if _last_sample_min.get(is_paper) != minute:
            _last_sample_min[is_paper] = minute
            changed = changed or bool(lock_rules)  # persist the lock's running peak once a minute
            await _append_sample(repo, now, key, round(mtm, 2), round(base, 2), len(mine))
            _LOG.info(
                "options_daily_book_exit_sample book=%s mtm=%.0f base=%.0f target=%.0f open=%d",
                key, mtm, base, amount(cfg.target_pct, base), len(mine),
            )  # fmt: skip
        target = amount(cfg.target_pct, base)
        if bs.get("target_hit") is None and mtm >= target:
            bs["target_hit"] = {
                "at": hhmmss, "mtm": round(mtm, 2), "target": round(target, 2),
                "target_pct": cfg.target_pct, "mode": cfg.mode,
            }  # fmt: skip
            changed = True
            verb = (
                "EXITING ALL + no new entries today"
                if cfg.mode == "live"
                else "would exit (shadow, no orders)"
            )
            reason = (
                f"OPTIONS {key.upper()} book hit Rs{mtm:,.0f} >= target Rs{target:,.0f} "
                f"({cfg.target_pct:g}% of Rs{base:,.0f} margin) at {hhmmss} -- {verb}"
            )
            _LOG.warning("options_daily_book_exit_target_hit book=%s %s", key, reason)
            if cfg.mode == "live":
                alert(is_paper, reason)  # shadow only logs: Telegram carries real actions only
                bs["exited"] = True
                await _save_book(
                    repo, day, key, bs
                )  # persist the decision BEFORE sending orders (restart safe)
                changed = False
                for p in mine:
                    for leg in list(p.income_legs + p.protection_legs):
                        await close_leg(
                            desk, p, leg, prices.get(leg.tradingsymbol), now,
                            f"{CLOSE_REASON} mtm={mtm:.0f} >= {target:.0f}",
                        )  # fmt: skip
        if changed:
            await _save_book(repo, day, key, bs)
