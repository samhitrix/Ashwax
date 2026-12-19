"""Orders view for the Options Trading tab, derived from `options_positions.legs`.

There is no per-order table for options, so each leg becomes one entry order (its own direction,
at its premium, at the position's opened_at) and, once the leg is closed, one exit order (opposite
side, at its exit_premium). Legs closed one at a time sit under legs["closed"] with their own
exit_at/reason; legs closed with the position carry exit_premium and take the position's
closed_at/exit_reason. A roll replaces the old leg in `legs`, so a rolled leg's orders are not
here: such positions are flagged `adjusted` for the dashboard to say so.

Charges per order use real_pnl.options_leg_charges with the broker the caller resolves (live: the
account holding the position; paper: charges.json paper_rates_broker) and the contract's exchange.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from src.risk.real_pnl import options_leg_charges

_IST = ZoneInfo("Asia/Kolkata")


def exchange_of(tradingsymbol: str) -> str:
    """BSE for BFO: contracts (SENSEX/BANKEX), else NSE."""
    return "BSE" if tradingsymbol.upper().startswith("BFO:") else "NSE"


def _iso(ts: Any) -> str:
    if ts is None:
        return ""
    return ts.isoformat() if isinstance(ts, datetime) else str(ts)


def order_time(order: dict[str, Any]) -> float:
    """Sort key: the order's time as epoch seconds (exit_at and DB timestamps carry different
    UTC offsets, so their strings don't sort); 0 when missing or unparseable."""
    try:
        return datetime.fromisoformat(str(order.get("at") or "").replace(" ", "T")).timestamp()
    except ValueError:
        return 0.0


def ist_day(order: dict[str, Any]) -> date | None:
    """The order's trading day in IST (a naive time is taken as IST); None when unparseable.
    The Orders tab is a per-day order book like the broker's, keyed on this."""
    try:
        ts = datetime.fromisoformat(str(order.get("at") or "").replace(" ", "T"))
    except ValueError:
        return None
    return (ts.astimezone(_IST) if ts.tzinfo else ts).date()


def _legs(raw: Any) -> dict[str, Any]:
    try:
        legs = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (TypeError, ValueError):
        return {}
    return legs if isinstance(legs, dict) else {}


def _order(
    row: dict[str, Any],
    leg: dict[str, Any],
    idx: int,
    broker: str,
    kind: str,
    side: str,
    price: float,
    at: str,
    reason: str,
) -> dict[str, Any]:
    """One executed order of `leg` with its charges."""
    qty = int(leg.get("lots") or 0) * int(leg.get("lot_size") or 0)
    symbol = str(leg.get("tradingsymbol") or "")
    exchange = exchange_of(symbol)
    position_id = str(row.get("position_id") or "")
    charges = options_leg_charges(side, price, qty, broker, exchange).as_dict()
    charges["total"] = round(sum(charges.values()), 4)
    return {
        "orderId": f"{position_id}:{idx}:{kind}",
        "positionId": position_id,
        "isPaper": bool(row.get("is_paper")),
        "kind": kind,
        "side": side,
        "tradingsymbol": symbol,
        "instrumentType": str(leg.get("instrument_type") or ""),
        "strike": float(leg.get("strike") or 0),
        "qty": qty,
        "price": price,
        "at": at,
        "reason": reason,
        "exchange": exchange,
        "broker": broker,
        "legClosed": leg.get("exit_premium") is not None,
        "charges": charges,
    }


def position_orders(row: dict[str, Any], broker: str) -> list[dict[str, Any]]:
    """Entry and exit orders of one options_positions row.

    Args:
        row: position_id, legs, opened_at, closed_at, exit_reason, is_paper.
        broker: rate card for the charges.

    Returns:
        One dict per order. Exit orders carry `legPnl` (gross, rupees); both orders of a closed
        leg carry `legClosed` = True.
    """
    legs = _legs(row.get("legs"))
    flat = [(leg, False) for leg in list(legs.get("protection", [])) + list(legs.get("income", []))]
    flat += [(leg, True) for leg in legs.get("closed", [])]
    out: list[dict[str, Any]] = []
    for i, (leg, closed_early) in enumerate(flat):
        direction = str(leg.get("direction") or "").upper()
        if direction not in ("BUY", "SELL") or leg.get("premium") is None:
            continue
        entry = float(leg["premium"])
        out.append(
            _order(row, leg, i, broker, "entry", direction, entry, _iso(row.get("opened_at")), "")
        )
        exit_px = leg.get("exit_premium")
        if exit_px is None:
            continue
        exit_f = float(exit_px)
        if closed_early:
            at = str(leg.get("exit_at") or _iso(row.get("closed_at")))
            reason = str(leg.get("reason") or "")
        else:
            at, reason = _iso(row.get("closed_at")), str(row.get("exit_reason") or "")
        exit_side = "SELL" if direction == "BUY" else "BUY"
        exit_order = _order(row, leg, i, broker, "exit", exit_side, exit_f, at, reason)
        sign = 1.0 if direction == "BUY" else -1.0
        exit_order["legPnl"] = round(sign * (exit_f - entry) * exit_order["qty"], 2)
        out.append(exit_order)
    return out
