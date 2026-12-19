"""What to do with the surviving short leg(s) once the first leg has been stopped -- for every strategy run by
the short-premium engine (per-leg stops). Rules and evidence: the design notes
and AG_breakeven_and_small_profit_exits.md.

- Ratchet: the survivor's stop follows its lowest price so far (low x (1 + sl_pct%)), only ever down and never
  above its normal stop.
- Breakeven: close everything left as soon as the whole position, after ALL charges and exit slippage, is back
  to zero or better.

Each has its own mode per strategy block: "off" | "record" (note the first would-be exit, close nothing) | "on".
This module only calculates; src/options/short_premium.py places the closes.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from src.options.paper_slippage import paper_close_price

if TYPE_CHECKING:
    from src.options.seller_desk import OpenPosition
    from src.options.structure_selector import OptionLeg

_LOG = logging.getLogger("options.survivor_exit")
MODES = ("off", "record", "on")
LOW_KEY = "leg_low"
RECORD_KEY = "survivor_record"
# A new low is written to the DB only when it is this much below the last written one (not every 10 s tick).
_SAVE_STEP = 0.98
# Brokers cap the number of changes to one order, so a resting exchange stop follows in steps of 10%; the
# engine itself always acts on the exact level.
_REST_STEP = 0.90


def ratchet_stop(entry: float, low: float, sl_pct: float) -> float:
    """Survivor stop: lowest price so far plus the normal stop %, never above the normal stop."""
    return min(entry, low) * (1.0 + sl_pct / 100.0)


def resting_trigger(current: float | None, wanted: float) -> float:
    """Trigger a resting exchange stop should hold: ``wanted``, or the current one until it is a full step away."""
    return wanted if current is None or wanted <= current * _REST_STEP + 1e-9 else current


def leg_low(pos: OpenPosition, leg: OptionLeg) -> float:
    """Lowest price seen for a short leg since entry (its entry price until one is seen)."""
    row = (pos.meta.get(LOW_KEY) or {}).get(leg.tradingsymbol)
    return float(row["low"]) if row else leg.premium


def track_low(pos: OpenPosition, leg: OptionLeg, ltp: float) -> bool:
    """Remember a new low. True when it is far enough below the last saved one to be written to the DB."""
    if ltp <= 0 or ltp >= leg_low(pos, leg):
        return False
    rows = pos.meta.setdefault(LOW_KEY, {})
    saved = float((rows.get(leg.tradingsymbol) or {}).get("saved", leg.premium))
    save = ltp <= saved * _SAVE_STEP
    rows[leg.tradingsymbol] = {"low": ltp, "saved": ltp if save else saved}
    return save


def net_if_closed(pos: OpenPosition, prices: dict[str, float], broker: str | None) -> float | None:
    """Rupees the whole position makes if every open leg is closed now, after all charges and modelled exit
    slippage. None when an open leg has no price (a blind mark must not trigger an exit)."""
    from src.risk.real_pnl import options_trade_charges  # noqa: PLC0415

    open_legs = pos.income_legs + pos.protection_legs
    if not open_legs or any(prices.get(leg.tradingsymbol, 0.0) <= 0 for leg in open_legs):
        return None
    rows = [
        (
            str(c["direction"]),
            float(c["premium"]),
            float(c["exit_premium"]),
            int(c.get("lots", 1)) * int(c.get("lot_size", 1)),
        )
        for c in pos.closed_legs
    ]
    gross = pos.closed_pnl
    for leg in open_legs:
        exit_px = paper_close_price(prices[leg.tradingsymbol], leg.direction, stop=False)
        sign = 1.0 if leg.direction == "BUY" else -1.0
        gross += sign * (exit_px - leg.premium) * leg.quantity
        rows.append((leg.direction, leg.premium, exit_px, leg.quantity))
    return gross - sum(options_trade_charges(rows, broker).as_dict().values())


def record(
    pos: OpenPosition,
    rule: str,
    now: datetime,
    *,
    leg: str | None,
    ltp: float | None,
    net: float | None,
) -> bool:
    """Record mode: note the FIRST time ``rule`` would have closed. True when it was newly noted."""
    rows = pos.meta.setdefault(RECORD_KEY, {})
    if rule in rows:
        return False
    row: dict[str, Any] = {
        "at": now.isoformat(),
        "leg": leg,
        "ltp": ltp,
        "net": None if net is None else round(net, 2),
    }
    rows[rule] = row
    _LOG.info(
        "survivor_exit_recorded id=%s type=%s rule=%s leg=%s ltp=%s net=%s (no order sent)",
        pos.position_id,
        pos.strategy_type,
        rule,
        leg,
        ltp,
        row["net"],
    )
    return True
