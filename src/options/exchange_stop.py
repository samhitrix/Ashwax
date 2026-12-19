"""Exchange-resting stops for the short-premium engine (the design notes).

Live stop exits slipped far more trigger -> fill than the bid-ask spread: the loss is the
engine's poll + market order after the breach. With ``exchange_stop`` on, every LIVE short leg also keeps an
SL-limit order resting at the exchange, so the stop fires there in milliseconds and still protects the leg
when the engine or the internet is down.

Single-owner rule: while a leg's stop rests, only that order may close the leg. Every other exit re-prices
the same order (SellerDesk._close_single_leg_locked); nothing here ever sends a second exit order.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.options.seller_desk import OpenPosition, SellerDesk
    from src.options.short_premium import ShortPremiumCfg
    from src.options.structure_selector import OptionLeg

_LOG = logging.getLogger("options.exchange_stop")

_MATRIX = Path(__file__).resolve().parent.parent / "brokers" / "capability_matrix.json"


@lru_cache(maxsize=1)
def _matrix() -> dict[str, dict[str, object]]:
    with _MATRIX.open(encoding="utf-8") as fh:
        data: dict[str, dict[str, object]] = json.load(fh)
    return data


def broker_exchange_stop_verified(broker: str | None) -> bool:
    """True only when ``broker`` passed the exchange-stop smoke test (capability_matrix.json
    ``exchange_stop_verified``). Unknown broker, missing key or None -> False: fail closed."""
    if not broker:
        return False
    return _matrix().get(broker, {}).get("exchange_stop_verified") is True


# ---------------------------------------------------------------------------------------------------
# Lifecycle. State per leg in pos.meta["exchange_stop"][tradingsymbol]:
#   live     {"state", "order_id", "trigger", "limit", "buffer_pct", "rescue_s", "reason",
#             "placed_at", "near_since"}
#   rejected {"state", "retried", "error", "at"}  -- placement refused; one retry, then the engine
#             stop alone guards the leg for the day
#   dead     {"state", "order_id", "status", "at"} -- cancelled/rejected outside us; never re-placed
#             (a re-placed stop on a leg the broker already squared off could OPEN a position)
# ---------------------------------------------------------------------------------------------------

META_KEY = "exchange_stop"
NEAR_FRACTION = 0.95  # a leg whose LTP reaches 95% of its resting trigger is watched every second
_AT_TRIGGER: dict[
    tuple[str, str], float
] = {}  # (position_id, symbol) -> monotonic first seen at/past trigger


def limit_for(trigger: float, buffer_pct: float) -> float:
    """Worst accepted price of the resting SL-limit BUY: trigger x (1 + buffer%)."""
    return round(trigger * (1.0 + buffer_pct / 100.0), 2)


def wanted(desk: SellerDesk, pos: OpenPosition, cfg: ShortPremiumCfg | None) -> bool:
    """exchange_stop on for this strategy, a LIVE position, on a broker that passed the smoke test."""
    if cfg is None or not cfg.exchange_stop or desk._pos_is_paper(pos):
        return False
    return broker_exchange_stop_verified(desk._live_broker_of(pos.exec_broker))


def live_stop(pos: OpenPosition, symbol: str) -> dict[str, Any] | None:
    row = (pos.meta.get(META_KEY) or {}).get(symbol)
    return row if isinstance(row, dict) and row.get("state") == "live" else None


async def _persist(desk: SellerDesk, pos: OpenPosition) -> None:
    from src.options.short_premium import _persist_meta  # noqa: PLC0415 -- avoids an import cycle

    await _persist_meta(desk, pos)


def _notify(desk: SellerDesk, pos: OpenPosition, reason: str) -> None:
    from src.options.short_premium import _alert, _alert_kw  # noqa: PLC0415

    _alert(desk, is_paper=desk._pos_is_paper(pos), reason=reason, **_alert_kw(pos.strategy_type))


async def ensure_stop(
    desk: SellerDesk,
    pos: OpenPosition,
    leg: OptionLeg,
    trigger: float,
    cfg: ShortPremiumCfg,
    now: datetime,
    reason: str,
) -> None:
    """Make the leg's resting stop sit at ``trigger``: place it, adopt it (restart), or move it."""
    if leg not in pos.income_legs:
        return  # never rest a stop on a closed leg: if it fired it would OPEN a position
    sym = leg.tradingsymbol
    rows: dict[str, Any] = pos.meta.setdefault(META_KEY, {})
    row = rows.get(sym)
    if isinstance(row, dict) and row.get("state") == "dead":
        return
    if isinstance(row, dict) and row.get("state") == "rejected" and row.get("retried"):
        return
    executor = desk._executor_for_position(pos)
    if executor is None:
        return
    limit = limit_for(trigger, cfg.exchange_stop_limit_buffer_pct)
    if isinstance(row, dict) and row.get("state") == "live":
        row["reason"] = reason
        if abs(float(row["trigger"]) - trigger) < 1e-9:
            return
        try:
            await executor.move_stop(row["order_id"], trigger, limit)
        except Exception as exc:  # noqa: BLE001 -- the engine stop still guards the leg
            _LOG.error(
                "exchange_stop_move_failed id=%s leg=%s order_id=%s trigger=%.2f err=%s",
                pos.position_id,
                sym,
                row["order_id"],
                trigger,
                exc,
            )
            _notify(desk, pos, f"exchange stop of {sym} could not move to {trigger:.2f}: {exc}")
            return
        _LOG.warning(
            "exchange_stop_moved id=%s leg=%s order_id=%s trigger=%.2f->%.2f limit=%.2f",
            pos.position_id,
            sym,
            row["order_id"],
            float(row["trigger"]),
            trigger,
            limit,
        )
        row.update(trigger=trigger, limit=limit)
        await _persist(desk, pos)
        return
    try:
        order_id = await executor.place_stop(leg, trigger, limit, pos.position_id)
    except Exception as exc:  # noqa: BLE001 -- the leg keeps today's engine stop
        first = row is None
        rows[sym] = {
            "state": "rejected",
            "retried": not first,
            "error": str(exc)[:200],
            "at": now.isoformat(),
        }
        _LOG.error(
            "exchange_stop_refused id=%s leg=%s trigger=%.2f limit=%.2f retry=%s err=%s",
            pos.position_id,
            sym,
            trigger,
            limit,
            first,
            exc,
        )
        if first:
            _notify(desk, pos, f"exchange stop for {sym} refused ({exc}); engine stop guards it")
        await _persist(desk, pos)
        return
    rows[sym] = {
        "state": "live",
        "order_id": order_id,
        "trigger": trigger,
        "limit": limit,
        "buffer_pct": cfg.exchange_stop_limit_buffer_pct,
        "rescue_s": cfg.exchange_stop_rescue_seconds,
        "reason": reason,
        "placed_at": now.isoformat(),
        "near_since": None,
    }
    _LOG.warning(
        "exchange_stop_placed id=%s leg=%s order_id=%s trigger=%.2f limit=%.2f",
        pos.position_id,
        sym,
        order_id,
        trigger,
        limit,
    )
    await _persist(desk, pos)


async def poll_stop(desk: SellerDesk, pos: OpenPosition, leg: OptionLeg, now: datetime) -> bool:
    """Read the leg's resting stop. FILLED -> book the leg at the stop's real average fill and return
    True. Cancelled/rejected outside us -> 'dead' (engine stop resumes, never re-placed). Callers hold
    the position lock or run inside it (SellerDesk._close_single_leg_locked)."""
    sym = leg.tradingsymbol
    row = live_stop(pos, sym)
    if row is None:
        return False
    executor = desk._executor_for_position(pos, allow_held=True)
    if executor is None:
        return False
    order = await executor.stop_status(row["order_id"])
    if order is None:
        return False
    if order.status == "FILLED":
        pos.meta[META_KEY].pop(sym, None)
        _AT_TRIGGER.pop((pos.position_id, sym), None)
        if leg in pos.income_legs or leg in pos.protection_legs:
            await desk._record_leg_exit(
                pos,
                leg,
                float(order.average_price),
                now=now,
                reason=f"{row.get('reason') or 'SHORT_PREMIUM_SL'} (exchange)",
                trigger=float(row["trigger"]),
                estimated=False,
                exit_method="exchange",
                stop_order_id=str(row["order_id"]),
            )
        await _persist(desk, pos)
        return True
    if order.status in ("CANCELLED", "REJECTED"):
        pos.meta[META_KEY][sym] = {
            "state": "dead",
            "order_id": row["order_id"],
            "status": order.status,
            "at": now.isoformat(),
        }
        _LOG.error(
            "exchange_stop_dead id=%s leg=%s order_id=%s status=%s reason=%s -- engine stop resumes",
            pos.position_id,
            sym,
            row["order_id"],
            order.status,
            order.rejection_reason,
        )
        _notify(desk, pos, f"exchange stop of {sym} {order.status}; engine stop guards it")
        await _persist(desk, pos)
    return False


def mark_near(pos: OpenPosition, symbol: str, ltp: float | None, now: datetime) -> None:
    """Flag (or clear) a leg for the 1 s rescue loop: LTP at >= NEAR_FRACTION of its resting trigger."""
    row = live_stop(pos, symbol)
    if row is None:
        return
    near = ltp is not None and ltp >= NEAR_FRACTION * float(row["trigger"])
    if near and not row.get("near_since"):
        row["near_since"] = now.isoformat()
    elif not near and row.get("near_since"):
        row["near_since"] = None
        _AT_TRIGGER.pop((pos.position_id, symbol), None)


def near_trigger_legs(desk: SellerDesk) -> list[tuple[OpenPosition, OptionLeg, dict[str, Any]]]:
    out = []
    for pos in list(desk.positions.values()):
        for leg in list(pos.income_legs):
            row = live_stop(pos, leg.tradingsymbol)
            if row is not None and row.get("near_since"):
                out.append((pos, leg, row))
    return out


async def rescue_once(desk: SellerDesk, now: datetime, mono: float | None = None) -> None:
    """One pass of the 1 s rescue: for each leg near its trigger, book a fill the exchange already
    made, or -- open and at/past the trigger for rescue_s -- close it through the same order
    (SellerDesk.close_single_leg re-prices it). No near leg -> no broker call."""
    mono = time.monotonic() if mono is None else mono
    for pos, leg, row in near_trigger_legs(desk):
        executor = desk._executor_for_position(pos)
        if executor is None:
            continue
        key = (pos.position_id, leg.tradingsymbol)
        async with desk._pos_lock(pos.position_id):
            if await poll_stop(desk, pos, leg, now):
                continue
        if live_stop(pos, leg.tradingsymbol) is None:
            continue
        ltp = await executor.last_price(leg.tradingsymbol)
        if ltp is None or ltp < float(row["trigger"]):
            _AT_TRIGGER.pop(key, None)
            continue
        first = _AT_TRIGGER.setdefault(key, mono)
        if mono - first < float(row.get("rescue_s") or 2.0):
            continue
        _LOG.warning(
            "exchange_stop_rescue id=%s leg=%s order_id=%s trigger=%.2f ltp=%.2f waited=%.1fs",
            pos.position_id,
            leg.tradingsymbol,
            row["order_id"],
            float(row["trigger"]),
            ltp,
            mono - first,
        )
        await desk.close_single_leg(
            pos,
            leg,
            ltp=ltp,
            now=now,
            reason=f"{row.get('reason') or 'SHORT_PREMIUM_SL'} (exchange rescue)",
            trigger=float(row["trigger"]),
        )
