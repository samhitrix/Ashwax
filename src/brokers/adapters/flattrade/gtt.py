"""
Flattrade resting triggers (GTT = one condition, OCO = stop + target): payloads and parsing.

Source: https://pi.flattrade.in/docs (PlaceGTTOrder, PlaceOCOOrder, GetPendingGTTOrder
and their modify / cancel calls). The docs do NOT say which OCO variable fires above
and which below, nor name the below-LTP alert type; the values here follow the Noren
convention and are proved by the live stop test before `gtt_native` is switched on.

Pure functions: no I/O. KiteAdapter's contract is mirrored (LIMIT legs only, long
positions are exited with SELL).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from src.brokers.adapters.flattrade.client import FlattradeError
from src.brokers.base import GTTOrder

AI_ABOVE = "LTP_A_O"
AI_BELOW = "LTP_B_O"
AI_OCO = "LMT_BOS_O"
VAR_ABOVE = "x"  # the target of a long position
VAR_BELOW = "y"  # its stop

Price = Callable[[float], str]  # rounds to the tick and formats for the wire


def leg_params(
    *, tsym: str, exch: str, qty: int, prd: str, price: str, uid: str, remarks: str
) -> dict[str, str]:
    """One exit order of an OCO."""
    return {
        "tsym": tsym,
        "exch": exch,
        "trantype": "S",
        "prctyp": "LMT",
        "prd": prd,
        "ret": "DAY",
        "actid": uid,
        "uid": uid,
        "ordersource": "API",
        "remarks": remarks,
        "qty": str(qty),
        "prc": price,
    }


def single_payload(
    *, tsym: str, exch: str, qty: int, prd: str, trigger: str, price: str, remarks: str
) -> dict[str, str]:
    """PlaceGTTOrder body for a stop that fires at or below `trigger`."""
    return {
        "tsym": tsym,
        "exch": exch,
        "ai_t": AI_BELOW,
        "validity": "GTT",
        "d": trigger,
        "remarks": remarks,
        "trantype": "S",
        "prctyp": "LMT",
        "prd": prd,
        "ret": "DAY",
        "qty": str(qty),
        "prc": price,
        "dscqty": "0",
        "ordersource": "API",
    }


def oco_payload(
    *,
    tsym: str,
    exch: str,
    target_trigger: str,
    stop_trigger: str,
    target_leg: dict[str, str],
    stop_leg: dict[str, str],
    remarks: str,
) -> dict[str, Any]:
    """PlaceOCOOrder body: the target above, the stop below, one cancels the other."""
    return {
        "tsym": tsym,
        "exch": exch,
        "ai_t": AI_OCO,
        "validity": "GTT",
        "remarks": remarks,
        "oivariable": [
            {"d": target_trigger, "var_name": VAR_ABOVE},
            {"d": stop_trigger, "var_name": VAR_BELOW},
        ],
        "place_order_params": target_leg,
        "place_order_params_leg2": stop_leg,
    }


def lower_keys(row: dict[str, Any]) -> dict[str, Any]:
    """The docs spell the id both `al_id` and `Al_id`; compare keys in lower case."""
    return {str(k).lower(): v for k, v in row.items()}


def alert_id(row: dict[str, Any]) -> str:
    return str(lower_keys(row).get("al_id") or "")


def is_oco(row: dict[str, Any]) -> bool:
    return str(lower_keys(row).get("ai_t") or "").upper() == AI_OCO


def _variable(row: dict[str, Any], name: str) -> float:
    for item in row.get("oivariable") or []:
        if isinstance(item, dict) and item.get("var_name") == name:
            return _number(item.get("d"))
    return 0.0


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def parse_pending(raw: dict[str, Any], symbol: str) -> GTTOrder:
    """A GetPendingGTTOrder row. A row with an id is always returned, even if its
    triggers cannot be read: a stop missing from this list would be placed twice."""
    row = lower_keys(raw)
    two = is_oco(row)
    stop = _variable(row, VAR_BELOW) if two else _number(row.get("d"))
    return GTTOrder(
        gtt_id=str(row.get("al_id") or ""),
        symbol=symbol,
        status="ACTIVE",
        gtt_type="TWO_LEG" if two else "SINGLE_LEG",
        sl_trigger=stop,
        target_trigger=_variable(row, VAR_ABOVE) if two else None,
        raw=raw,
    )


def amended(
    raw: dict[str, Any], params: dict[str, Any], price: Price
) -> tuple[str, dict[str, Any]]:
    """(endpoint, body) that changes a pending trigger. `params` is KiteAdapter's:
    sl_trigger, target_trigger, quantity. A moved trigger carries its limit with it.

    Raises:
        FlattradeError: the pending row does not hold enough to rebuild the order, so
            nothing is sent and the existing trigger stays in force.
    """
    row = lower_keys(raw)
    gtt_id = str(row.get("al_id") or "")
    qty = params.get("quantity")
    base = {k: row[k] for k in ("tsym", "exch", "ai_t", "validity", "remarks") if k in row}
    missing = [k for k in ("tsym", "exch", "ai_t") if k not in base]
    if not is_oco(row):
        needed = ("d", "trantype", "prctyp", "prd", "qty", "prc")
        missing += [k for k in needed if k not in row]
        if missing:
            raise FlattradeError(f"GTT {gtt_id}: pending row lacks {missing}; left unchanged")
        body = {**base, **{k: str(row[k]) for k in needed}, "al_id": gtt_id}
        if params.get("sl_trigger") is not None:
            body["d"] = body["prc"] = price(float(params["sl_trigger"]))
        if qty is not None:
            body["qty"] = str(int(qty))
        body.update(ret="DAY", dscqty="0", ordersource="API")
        return "ModifyGTTOrder", body

    legs = [row.get("place_order_params"), row.get("place_order_params_leg2")]
    target_trigger, stop_trigger = _variable(row, VAR_ABOVE), _variable(row, VAR_BELOW)
    if missing or not all(isinstance(leg, dict) for leg in legs) or not stop_trigger:
        raise FlattradeError(f"OCO {gtt_id}: pending row lacks its legs; left unchanged")
    target_leg, stop_leg = dict(legs[0]), dict(legs[1])  # type: ignore[arg-type]
    if params.get("target_trigger") is not None:
        target_trigger = float(params["target_trigger"])
        target_leg["prc"] = price(target_trigger)
    if params.get("sl_trigger") is not None:
        stop_trigger = float(params["sl_trigger"])
        stop_leg["prc"] = price(stop_trigger)
    if qty is not None:
        target_leg["qty"] = stop_leg["qty"] = str(int(qty))
    for leg in (target_leg, stop_leg):
        leg.setdefault("tsym", str(base["tsym"]))
        leg.setdefault("exch", str(base["exch"]))
    body = oco_payload(
        tsym=str(base["tsym"]),
        exch=str(base["exch"]),
        target_trigger=price(target_trigger),
        stop_trigger=price(stop_trigger),
        target_leg=target_leg,
        stop_leg=stop_leg,
        remarks=str(base.get("remarks") or ""),
    )
    body["al_id"] = gtt_id
    return "ModifyOCOOrder", body
