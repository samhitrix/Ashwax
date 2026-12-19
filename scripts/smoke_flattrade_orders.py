"""Smallest-size LIVE test of Flattrade orders. REAL MONEY, run by the operator.

Usage:  python scripts/smoke_flattrade_orders.py --symbol <liquid NSE stock>   (1 share)
        python scripts/smoke_flattrade_orders.py --option NIFTY               (1 lot, bought)
        python scripts/smoke_flattrade_orders.py --option SENSEX
        python scripts/smoke_flattrade_orders.py --symbol <stock> --trigger   (a stop that fires)
        python scripts/smoke_flattrade_orders.py --symbol <stock> --gtt       (resting stop, no trade)

Sends, one confirmation at a time: a resting LIMIT buy, a modify, a cancel, a MARKET
(IOC limit) buy of 1 share MIS, an SL-M, its cancel and a MARKET exit. It refuses a
symbol that already has a position or an open order, and on any stop or error it cancels
what it left open and sells the share it bought.

The running service is not touched: live orders are switched on in THIS process only;
capability_matrix.json stays false. Raw order / trade / position books are saved under
logs/ (gitignored) so the reply parsing can be checked afterwards.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from src.brokers.base import (  # noqa: E402
    BrokerInterface,
    GTTRequest,
    Order,
    OrderRequest,
)

_TERMINAL = ("FILLED", "CANCELLED", "REJECTED")
Ask = Callable[[str], bool]


class SmokeStop(Exception):
    """The operator said no, or a step did not behave."""


def _request(
    symbol: str,
    direction: str,
    order_type: str,
    price: float | None = None,
    trigger: float | None = None,
    *,
    exchange: str = "NSE",
    quantity: int = 1,
) -> OrderRequest:
    return OrderRequest(
        symbol=symbol,
        exchange=exchange,
        direction=direction,
        quantity=quantity,
        order_type=order_type,
        product="INTRADAY",
        validity="DAY",
        agent_trade_id="FT-SMOKE",
        signal_id="",
        tag="smoke",
        price=price,
        trigger_price=trigger,
    )


async def _net_qty(broker: BrokerInterface, symbol: str) -> int:
    return sum(
        p.quantity if p.direction == "long" else -p.quantity
        for p in await broker.get_positions()
        if p.symbol == symbol and p.product == "INTRADAY"
    )


async def _open_orders(broker: BrokerInterface, symbol: str) -> list[Order]:
    return [
        o for o in await broker.get_all_orders() if o.symbol == symbol and o.status not in _TERMINAL
    ]


async def _wait(broker: BrokerInterface, order_id: str, want: str, poll_seconds: float) -> Order:
    """The order once it reaches `want`; SmokeStop if it ends otherwise or never does."""
    seen = "not listed"
    for _ in range(10):
        try:
            order = await broker.get_order_status(order_id)
        except KeyError:
            order = None
        if order is not None:
            seen = f"{order.status} {order.rejection_reason or ''}".strip()
            if order.status == want:
                print(f"  OK   order {order_id}: {order.status} @ {order.average_price}")
                return order
            if order.status in _TERMINAL:
                break
        await asyncio.sleep(poll_seconds)
    raise SmokeStop(f"order {order_id}: expected {want}, broker says {seen}")


async def _cleanup(
    broker: BrokerInterface,
    symbol: str,
    bought: bool,
    poll_seconds: float,
    exchange: str = "NSE",
    quantity: int = 1,
) -> None:
    """Cancel anything resting on the symbol (there was none at start), then sell what was
    bought."""
    try:
        for order in await _open_orders(broker, symbol):
            print(f"  cleanup: cancelling order {order.broker_order_id}")
            await broker.cancel_order(order.broker_order_id)
        held = await _net_qty(broker, symbol) if bought else 0
        if held > 0:
            print(f"  cleanup: selling the {held} bought by this test")
            sell = _request(symbol, "SELL", "MARKET", exchange=exchange, quantity=held)
            oid = await broker.place_order(sell)
            await _wait(broker, oid, "FILLED", poll_seconds)
    except Exception as exc:  # noqa: BLE001 -- the operator must hear about it
        print(f"  CLEANUP FAILED: {type(exc).__name__}: {exc}")
        print(f"  CHECK THE FLATTRADE APP NOW: {symbol} may have an open order or position.")


async def _wait_for_stop(
    broker: BrokerInterface, order_id: str, poll_seconds: float, polls: int = 300
) -> None:
    """Wait for a live stop to trigger and fill, running the watchdog as the service does."""
    for _ in range(polls):
        chase = getattr(broker, "chase_triggered_stops", None)
        if chase is not None:
            await chase()
        order = await broker.get_order_status(order_id)
        if order.status == "FILLED":
            print(f"  OK   stop {order_id} triggered and filled @ {order.average_price}")
            return
        if order.status in _TERMINAL:
            raise SmokeStop(f"stop {order_id} ended {order.status} {order.rejection_reason or ''}")
        await asyncio.sleep(poll_seconds)
    raise SmokeStop(f"stop {order_id} did not trigger in time (price never reached it)")


async def run_gtt(
    broker: BrokerInterface, symbol: str, ask: Ask, *, wait_seconds: float = 15.0
) -> bool:
    """Rest a stop+target far from the market, move it, cancel it. Nothing is bought.

    If the two conditions were the wrong way round, one would be true at once and the
    trigger would disappear from the pending list -- that fails the test.
    """
    key = f"NSE:{symbol}"
    ltp = (await broker.get_ltp([key])).get(key, 0.0)
    if ltp <= 0:
        print(f"REFUSED: no price for {symbol}")
        return False
    gtt_id = ""

    async def pending() -> bool:
        return gtt_id in {g.gtt_id for g in await broker.get_all_gtts()}

    try:
        if not ask(f"GTT on {symbol}: stop {ltp * 0.85:.2f}, target {ltp * 1.15:.2f} (LTP {ltp})"):
            raise SmokeStop("not placed")
        gtt_id = await broker.place_gtt(
            GTTRequest(
                symbol=symbol,
                product="DELIVERY",
                gtt_type="TWO_LEG",
                quantity=1,
                agent_trade_id="FT-SMOKE",
                sl_trigger=ltp * 0.85,
                sl_order_type="LIMIT",
                sl_price=ltp * 0.84,
                target_trigger=ltp * 1.15,
                target_price=ltp * 1.15,
            )
        )
        await asyncio.sleep(wait_seconds)
        if not await pending():
            raise SmokeStop("the trigger is no longer pending: it fired at once or was refused")
        await broker.modify_gtt(gtt_id, {"sl_trigger": ltp * 0.84})
        if not await pending():
            raise SmokeStop("gone after the change")
        await broker.cancel_gtt(gtt_id)
        if await pending():
            raise SmokeStop("still pending after cancel")
    except Exception as exc:  # noqa: BLE001
        print(f"  FAIL {type(exc).__name__}: {exc}")
        if gtt_id:
            print(f"  CHECK THE FLATTRADE APP: remove GTT {gtt_id} if it is still there.")
        return False
    return True


async def run(
    broker: BrokerInterface,
    symbol: str,
    ask: Ask,
    *,
    exchange: str = "NSE",
    quantity: int = 1,
    trigger: bool = False,
    stop_only: bool = False,
    tick: float = 0.05,
    poll_seconds: float = 1.0,
) -> bool:
    """Run the round trip. True only if every step behaved and the symbol ends flat.

    stop_only: just the live stop -- buy, stop ONE TICK under the market, let it fire.
    Skips steps 1, 2 and 4 (rest / modify / cancel), which never fill and so prove nothing
    more on a rerun. The stop sits one `tick` under the price, not a fixed 10 paise: on a
    quiet stock 10 paise may never trade in the wait (the day's low stayed above a stop set
    10 paise under the price, so it rightly never fired)."""
    trigger = trigger or stop_only
    if await _net_qty(broker, symbol) or await _open_orders(broker, symbol):
        print(f"REFUSED: {symbol} already has a position or open order. Pick another symbol.")
        return False
    key = f"{exchange}:{symbol}"
    ltp = (await broker.get_ltp([key])).get(key, 0.0)
    if ltp <= 0:
        print(f"REFUSED: no price for {symbol}")
        return False
    option = exchange in ("NFO", "BFO")
    rest, stop = (0.7, 0.7) if option else (0.98, 0.99)  # options swing far more

    def order(direction: str, order_type: str, **kw: float) -> OrderRequest:
        return _request(symbol, direction, order_type, exchange=exchange, quantity=quantity, **kw)

    def confirm(step: str) -> None:
        if not ask(step):
            raise SmokeStop(f"stopped at: {step}")

    bought = False
    try:
        if not stop_only:
            confirm(f"1. LIMIT BUY {quantity} {symbol} @ {ltp * rest:.2f} (LTP {ltp}; should rest)")
            oid = await broker.place_order(order("BUY", "LIMIT", price=ltp * rest))
            await _wait(broker, oid, "OPEN", poll_seconds)
            confirm(f"2. MODIFY it to {ltp * rest * 0.99:.2f}, then cancel it")
            await broker.modify_order(oid, {"price": ltp * rest * 0.99})
            await _wait(broker, oid, "OPEN", poll_seconds)
            await broker.cancel_order(oid)
            await _wait(broker, oid, "CANCELLED", poll_seconds)

        confirm(f"3. MARKET BUY {quantity} {symbol} - REAL FILL, about Rs {ltp * quantity:.0f}")
        bought = True  # set first: a failed call may still have reached the exchange
        oid = await broker.place_order(order("BUY", "MARKET"))
        await _wait(broker, oid, "FILLED", poll_seconds)
        if await _net_qty(broker, symbol) != quantity:
            raise SmokeStop(f"filled, but the position book does not show exactly {quantity}")

        if not stop_only:
            confirm(f"4. SL-M SELL {quantity} trigger {ltp * stop:.2f}, then cancel it")
            oid = await broker.place_order(order("SELL", "SL-M", trigger=ltp * stop))
            await _wait(broker, oid, "OPEN", poll_seconds)
            await broker.cancel_order(oid)
            await _wait(broker, oid, "CANCELLED", poll_seconds)

        if trigger:
            near = round((await broker.get_ltp([key])).get(key, ltp) - tick, 2)
            confirm(
                f"5. SL-M SELL {quantity} trigger {near:.2f}, just under the market: LET IT FIRE"
            )
            oid = await broker.place_order(order("SELL", "SL-M", trigger=near))
            await _wait_for_stop(broker, oid, poll_seconds)
        else:
            confirm(f"5. MARKET SELL {quantity} {symbol} (exit)")
            oid = await broker.place_order(order("SELL", "MARKET"))
            await _wait(broker, oid, "FILLED", poll_seconds)
        if await _net_qty(broker, symbol):
            raise SmokeStop("exit filled, but the position book is not flat")
    except Exception as exc:  # noqa: BLE001 -- every failure ends in the cleanup
        print(f"  FAIL {type(exc).__name__}: {exc}")
        await _cleanup(broker, symbol, bought, poll_seconds, exchange, quantity)
        return False
    except BaseException:  # Ctrl-C
        await _cleanup(broker, symbol, bought, poll_seconds, exchange, quantity)
        raise
    return True


async def _save_books(adapter: Any, path: Path) -> None:
    """Raw books, for checking the parsing. UserDetails keeps only the enablement lists
    (the rest holds personal account data)."""
    books: dict[str, Any] = {}
    for name in ("OrderBook", "TradeBook", "PositionBook", "GetPendingGTTOrder"):
        try:
            books[name] = await adapter._book(name, {})  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            books[name] = f"{type(exc).__name__}: {exc}"
    details = adapter._user_details or {}  # noqa: SLF001
    books["UserDetails"] = {k: details.get(k) for k in ("orarr", "prarr", "exarr")}
    path.parent.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 -- one-shot CLI
    path.write_text(json.dumps(books, indent=1), encoding="utf-8")  # noqa: ASYNC240
    print(f"Raw books saved to {path}")


# Index spot and how far out of the money the test call is bought (cheaper premium).
_INDEX_SPOT = {"NIFTY": ("NFO", "NSE:NIFTY 50"), "SENSEX": ("BFO", "BSE:SENSEX")}
_OTM = 1.02


async def _pick_option(broker: Any, index: str) -> tuple[str, str, int]:
    """(exchange, call tradingsymbol, lot size): next expiry after today, about 2% OTM."""
    exchange, spot_symbol = _INDEX_SPOT[index]
    spot = (await broker.get_ltp([spot_symbol]))[spot_symbol]
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    calls = [
        i
        for i in await broker.get_instruments(exchange)
        if i.name == index and i.instrument_type == "CE" and i.expiry and i.expiry.date() > today
    ]
    expiry = min(i.expiry for i in calls)
    pick = min((i for i in calls if i.expiry == expiry), key=lambda i: abs(i.strike - spot * _OTM))
    return exchange, pick.symbol, pick.lot_size


async def _tick_for(broker: Any, exchange: str, symbol: str) -> float | None:
    """The contract's tick size from the broker's instrument list (None if not listed)."""
    for i in await broker.get_instruments(exchange):
        if i.symbol == symbol:
            return float(i.tick_size)
    return None


async def _main_async(args: argparse.Namespace) -> bool:
    from src.brokers.adapters.flattrade import adapter as adapter_module

    # The switch exists to be lifted by exactly this test; in memory, this process only.
    adapter_module._CAPS["live_orders_verified"] = True  # noqa: SLF001
    adapter = adapter_module.FlattradeAdapter.from_env()
    status = await adapter.get_session_status()
    if not status.is_valid:
        print("No valid session - run: python -m src.brokers.flattrade_auth --auto")
        return False

    def ask(step: str) -> bool:
        return input(f"{step}\n   type yes to send: ").strip().lower() == "yes"

    ok = False
    try:
        if args.gtt:
            ok = await run_gtt(adapter, args.symbol.strip().upper(), ask)
        else:
            if args.option:
                exchange, symbol, lot = await _pick_option(adapter, args.option)
            else:
                exchange, symbol, lot = "NSE", args.symbol.strip().upper(), 1
            tick = await _tick_for(adapter, exchange, symbol)
            if tick is None or tick <= 0:
                print(f"REFUSED: no tick size for {exchange}:{symbol} in the instrument list")
            else:
                ok = await run(
                    adapter, symbol, ask, exchange=exchange, quantity=lot,
                    trigger=args.trigger, stop_only=args.stop_only, tick=tick,
                )  # fmt: skip
    finally:
        stamp = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y%m%d_%H%M%S")
        await _save_books(adapter, ROOT / "logs" / f"smoke_flattrade_{stamp}.json")
    print("RESULT: PASS" if ok else "RESULT: FAIL")
    return ok


def main() -> None:
    from dotenv import load_dotenv
    from src.market import sessions

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--symbol", help="liquid NSE stock, e.g. a low-priced one")
    what.add_argument("--option", choices=sorted(_INDEX_SPOT), help="buy and sell one lot")
    parser.add_argument("--trigger", action="store_true", help="let a stop actually fire")
    parser.add_argument(
        "--stop-only",
        action="store_true",
        help="only the live stop: buy, stop one tick under the market, let it fire",
    )
    parser.add_argument("--gtt", action="store_true", help="test the resting stop (with --symbol)")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env", override=True)
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    # Stop at 15:00: MIS square-off follows and a late cleanup order could be refused.
    if sessions.order_variety_at(now) != sessions.REGULAR or now.hour >= 15:
        raise SystemExit("Run this in market hours, before 15:00 IST.")
    if args.gtt and args.stop_only:
        raise SystemExit("--stop-only and --gtt are separate tests")
    if args.gtt and not args.symbol:
        raise SystemExit("--gtt needs --symbol")
    raise SystemExit(0 if asyncio.run(_main_async(args)) else 1)


if __name__ == "__main__":
    main()
