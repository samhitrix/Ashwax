"""Seller-desk multi-leg execution — protection-first submission + partial-fill
triage + naked-exposure watchdog (options_spec.md §9).

THE KEY INVARIANT: protection (long) legs are submitted and confirmed FILLED
before income (short) legs are ever submitted. This makes naked short
exposure structurally impossible in the normal path — the watchdog is a
defense-in-depth backup for the abnormal path (partial fills, restarts),
never the primary safety mechanism.

HARD RULE (options_spec.md §9, non-configurable): no naked short option is
ever held for more than 60 seconds.

Simplification, stated plainly rather than silently narrowed: spec's CASE B
partial-fill triage allows a 5-minute retry of the unfilled income leg
before closing the orphaned protection leg. This implementation closes
immediately on zero income fills instead of retrying — fewer moving parts,
strictly more conservative (stops theta bleed sooner), documented here as a
deliberate scope cut, not an oversight.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from src.brokers.base import OrderRequest

if TYPE_CHECKING:
    from src.brokers.base import BrokerInterface, Order, OrderMarginResult
    from src.options.structure_selector import OptionLeg

_LOG = logging.getLogger("options.leg_executor")

_POLL_INTERVAL_SECONDS = 2.0
_FILL_TIMEOUT_SECONDS = 30.0
_NAKED_EXPOSURE_MAX_SECONDS = 60.0  # HARD RULE — not configurable
_WATCHDOG_POLL_SECONDS = 1.0
_SETTLE_READS = 3  # attempts to read an order's final state after cancelling it


@dataclass
class LegFillState:
    leg: OptionLeg
    order_id: str
    filled: bool = False
    rejected: bool = False
    partial: bool = False  # filled for fewer lots than asked; leg.lots is what filled
    unknown: bool = False  # the broker would not say whether it filled


@dataclass
class ExecutionResult:
    position_id: str
    outcome: str = (
        "PENDING"  # ALL_FILLED | ALL_REJECTED | PARTIAL_DEGRADED | PARTIAL_EMERGENCY_CLOSED
        # | PARTIAL_CLOSE_FAILED (a leg was refused and a filled one could not be bought back)
    )
    protection_legs: list[LegFillState] = field(default_factory=list)
    income_legs: list[LegFillState] = field(default_factory=list)


def _split_symbol(tradingsymbol: str) -> tuple[str, str]:
    if ":" in tradingsymbol:
        exch, sym = tradingsymbol.split(":", 1)
        return exch, sym
    return "NFO", tradingsymbol


class OptionsLegExecutor:
    """Protection-first multi-leg executor with a naked-exposure watchdog."""

    def __init__(
        self,
        broker: BrokerInterface,
        *,
        poll_interval_seconds: float = _POLL_INTERVAL_SECONDS,
        fill_timeout_seconds: float = _FILL_TIMEOUT_SECONDS,
    ) -> None:
        self._broker = broker
        self._poll_interval = poll_interval_seconds
        self._fill_timeout = fill_timeout_seconds
        self._naked_positions: dict[str, float] = {}
        self._position_locks: dict[str, asyncio.Lock] = {}
        # Paper brokers model their own fill price; only a real broker's fill is the truth.
        self._real_fills = not callable(getattr(broker, "hint_prices", None))
        # Legs booked at a quote because the broker's fill couldn't be read in time. The closed
        # fill sweep corrects them; the desk marks them estimated meanwhile.
        self.estimated_closes: set[str] = set()
        # Exit price of the leg a roll bought back, for the desk to book (keyed by symbol).
        self.roll_exits: dict[str, float | None] = {}

    def hint_prices(self, prices: dict[str, float]) -> None:
        """Paper brokers only: hand the simulated fill the prices the decision was just made on (no extra
        Kite round trip). No-op for real brokers."""
        hint = getattr(self._broker, "hint_prices", None)
        if callable(hint):
            hint(prices)

    async def net_quantities(self) -> dict[str, int]:
        """The broker's own net position per instrument, keyed "EXCH:SYMBOL", signed (+ long,
        - short). Read-only; the broker is the truth used to reconcile a partial close."""
        net: dict[str, int] = {}
        for p in await self._broker.get_positions():
            key = f"{p.exchange}:{p.symbol}"
            net[key] = net.get(key, 0) + (p.quantity if p.direction == "long" else -p.quantity)
        return net

    async def product_quantities(self) -> dict[tuple[str, str], int]:
        """net_quantities split by product, so MIS and NRML holdings in one strike stay apart."""
        net: dict[tuple[str, str], int] = {}
        for p in await self._broker.get_positions():
            key = (f"{p.exchange}:{p.symbol}", p.product)
            net[key] = net.get(key, 0) + (p.quantity if p.direction == "long" else -p.quantity)
        return net

    async def last_price(self, tradingsymbol: str) -> float | None:
        """The broker's LTP for one "EXCH:SYMBOL" (None if not quoted). Read-only."""
        return (await self._broker.get_ltp([tradingsymbol])).get(tradingsymbol)

    def lock_for(self, position_id: str) -> asyncio.Lock:
        """Shared per-position lock (options_spec.md §19) — also used by
        margin_monitor and position_manager so exactly one actor handles any
        given position at a time."""
        if position_id not in self._position_locks:
            self._position_locks[position_id] = asyncio.Lock()
        return self._position_locks[position_id]

    def _build_order_request(self, leg: OptionLeg, signal_id: str, tag: str) -> OrderRequest:
        exch, sym = _split_symbol(leg.tradingsymbol)
        return OrderRequest(
            symbol=sym,
            exchange=exch,
            direction=leg.direction,
            quantity=leg.quantity,
            order_type="MARKET",
            product=leg.product,
            validity="DAY",
            agent_trade_id=f"{signal_id}-{leg.instrument_type}-{int(leg.strike)}"[:32],
            signal_id=signal_id,
            tag=tag,
        )

    async def get_order_margin_for_structure(
        self,
        protection_legs: list[OptionLeg],
        income_legs: list[OptionLeg],
        signal_id: str,
    ) -> OrderMarginResult:
        """Real pre-trade margin for a prospective structure — read-only,
        places nothing. Reuses the exact OrderRequest shape execute_structure
        would submit, so the margin call and the real order never diverge."""
        requests = [
            self._build_order_request(leg, signal_id, "opt-protection") for leg in protection_legs
        ] + [self._build_order_request(leg, signal_id, "opt-income") for leg in income_legs]
        return await self._broker.get_order_margin(requests)

    async def free_margin(self) -> float:
        """F&O-usable margin free at this broker right now."""
        return float((await self._broker.get_margins()).fno_usable)

    async def _place_leg(self, leg: OptionLeg, signal_id: str, tag: str) -> str:
        req = self._build_order_request(leg, signal_id, tag)
        order_id = await self._broker.place_order(req)
        _LOG.debug(
            "leg_executor_leg_placed signal=%s symbol=%s direction=%s strike=%s type=%s "
            "qty=%d tag=%s order_id=%s",
            signal_id,
            leg.tradingsymbol,
            leg.direction,
            leg.strike,
            leg.instrument_type,
            leg.quantity,
            tag,
            order_id,
        )
        return order_id

    async def _poll_until_filled(self, states: list[LegFillState], timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pending = [s for s in states if not s.filled and not s.rejected]
            if not pending:
                return
            for s in pending:
                try:
                    order = await self._broker.get_order_status(s.order_id)
                except Exception as exc:  # noqa: BLE001 -- the order is out; keep polling
                    _LOG.warning("leg_order_unread order_id=%s err=%s", s.order_id, exc)
                    continue
                if order.status == "FILLED":
                    self._mark_filled(s, order)
                    _LOG.debug("poll_until_filled_found order_id=%s action=filled", s.order_id)
                elif order.status == "REJECTED":
                    s.rejected = True
                    _LOG.debug("poll_until_filled_found order_id=%s action=rejected", s.order_id)
            if all(s.filled or s.rejected for s in states):
                return
            await asyncio.sleep(self._poll_interval)

    async def _cancel_leg(self, order_id: str) -> bool:
        """True when the broker accepted the cancel (the order was still working)."""
        try:
            await self._broker.cancel_order(order_id)
        except Exception as exc:  # noqa: BLE001 — best-effort cancel
            _LOG.warning("leg_cancel_failed order_id=%s err=%s", order_id, exc)
            return False
        return True

    def _mark_filled(self, state: LegFillState, order: Order) -> None:
        state.filled = True
        # P&L and the stop trigger key off premium, so it must be the real fill.
        if self._real_fills and order.average_price:
            state.leg.premium = float(order.average_price)

    async def _read_order(self, order_id: str) -> Order | None:
        """The broker's view of one order, None when it cannot be read."""
        for _ in range(_SETTLE_READS):
            try:
                return await self._broker.get_order_status(order_id)
            except Exception as exc:  # noqa: BLE001 -- retried; None = unknown
                _LOG.warning("leg_order_unread order_id=%s err=%s", order_id, exc)
            await asyncio.sleep(self._poll_interval)
        return None

    async def _settle(self, state: LegFillState) -> None:
        """Cancel a leg that has not filled in time, then learn what really happened: a fill
        can beat the cancel, or be partial. A leg the broker will not describe is `unknown`,
        never assumed unfilled."""
        if state.filled or state.rejected:
            return
        cancelled = await self._cancel_leg(state.order_id)
        order = await self._read_order(state.order_id)
        if order is None:
            state.unknown = True
        elif order.status == "FILLED":
            self._mark_filled(state, order)
        elif order.filled_quantity >= state.leg.lot_size:
            state.leg.lots = order.filled_quantity // state.leg.lot_size
            state.partial = True
            self._mark_filled(state, order)
        elif order.filled_quantity > 0 or not (
            cancelled or order.status in ("CANCELLED", "REJECTED")
        ):
            state.unknown = True

    async def _unwind(self, states: list[LegFillState], signal_id: str) -> list[str]:
        """Close every filled leg of an abandoned structure. Returns the symbols that are, or
        may be, still open at the broker."""
        stuck: list[str] = []
        for state in states:
            symbol = state.leg.tradingsymbol
            if state.unknown:
                stuck.append(symbol)
            elif state.filled:
                try:
                    await self._market_close_leg(state.leg, signal_id)
                except Exception as exc:  # noqa: BLE001 -- keep unwinding the others
                    _LOG.critical("leg_unwind_failed symbol=%s err=%s", symbol, exc)
                    stuck.append(symbol)
        return stuck

    def _alert_unmanaged(self, position_id: str, message: str) -> None:
        from src.infrastructure import operator_alerts  # noqa: PLC0415

        _LOG.critical("leg_state_unmanaged position_id=%s %s", position_id, message)
        operator_alerts.raise_alert(
            f"Options {position_id}: {message}",
            source=f"options_leg_state:{position_id}",
            tier="CRITICAL",
        )

    async def close_leg(self, leg: OptionLeg, signal_id: str) -> float | None:
        """Public wrapper — used by position_manager/margin_monitor/expiry_guardian
        sweeps (via seller_desk.py) to close a single leg at market.

        Returns the broker's real average fill. If that can't be read in time the leg is still
        closed, and the LTP captured before the order is returned, marked in ``estimated_closes``
        for the closed fill sweep to correct. ``None`` if the LTP also failed. Raises if the
        broker refuses the close, or it did not fill in time and was cancelled, so the caller
        keeps the leg open and retries.
        """
        return await self._market_close_leg(leg, signal_id)

    async def _market_close_leg(self, leg: OptionLeg, signal_id: str) -> float | None:
        exch, sym = _split_symbol(leg.tradingsymbol)
        exit_dir = "SELL" if leg.direction == "BUY" else "BUY"
        exit_price: float | None = None
        try:
            quotes = await self._broker.get_ltp([leg.tradingsymbol])
            exit_price = quotes.get(leg.tradingsymbol)
        except (
            Exception
        ) as exc:  # noqa: BLE001 — LTP is for P&L bookkeeping, never blocks the close
            _LOG.warning("leg_close_ltp_fetch_failed symbol=%s err=%s", leg.tradingsymbol, exc)
        order_id = await self._broker.place_order(
            OrderRequest(
                symbol=sym,
                exchange=exch,
                direction=exit_dir,
                quantity=leg.quantity,
                order_type="MARKET",
                product=leg.product,
                validity="DAY",
                agent_trade_id=f"{signal_id}-CLOSE-{int(leg.strike)}"[:32],
                signal_id=signal_id,
                tag="opt-emergency-close",
            )
        )
        if not self._real_fills:
            return exit_price
        fill = await self._await_close_fill(order_id, leg)
        return fill if fill is not None else exit_price

    async def place_stop(self, leg: OptionLeg, trigger: float, limit: float, signal_id: str) -> str:
        """Rest an SL-limit exit for ``leg`` at the exchange (src/options/exchange_stop.py). Only the
        common vocabulary every adapter maps (order_type "SL", trigger_price, price); each adapter
        rounds to the instrument tick."""
        exch, sym = _split_symbol(leg.tradingsymbol)
        return await self._broker.place_order(
            OrderRequest(
                symbol=sym,
                exchange=exch,
                direction="SELL" if leg.direction == "BUY" else "BUY",
                quantity=leg.quantity,
                order_type="SL",
                product=leg.product,
                validity="DAY",
                agent_trade_id=f"{signal_id}-XS-{int(leg.strike)}"[:32],
                signal_id=signal_id,
                tag="opt-xstop",
                price=limit,
                trigger_price=trigger,
            )
        )

    async def stop_status(self, order_id: str) -> Order | None:
        """The resting stop as the broker sees it; None when it cannot be read."""
        return await self._read_order(order_id)

    async def move_stop(self, order_id: str, trigger: float, limit: float) -> None:
        """Move a resting stop's trigger and limit (e.g. sl_to_cost). Raises if the broker refuses."""
        await self._broker.modify_order(order_id, {"trigger_price": trigger, "price": limit})

    async def close_via_stop(
        self, leg: OptionLeg, order_id: str, price: float, signal_id: str
    ) -> float | None:
        """Close a leg that owns a resting stop THROUGH that order: re-price it to a marketable
        LIMIT (no broker accepts MARKET by modify everywhere) and wait for its fill. If the broker
        refuses the modify, cancel and read: a fill that beat us is returned, a dead order falls
        back to today's market close, anything still working raises (never a second live order)."""
        try:
            await self._broker.modify_order(order_id, {"order_type": "LIMIT", "price": price})
        except Exception as exc:  # noqa: BLE001 -- decided below from the order's real state
            _LOG.warning("leg_stop_reprice_refused order_id=%s err=%s", order_id, exc)
            await self._cancel_leg(order_id)
            order = await self._read_order(order_id)
            if order is not None and order.status == "FILLED":
                return float(order.average_price)
            if order is not None and order.status in ("CANCELLED", "REJECTED"):
                return await self._market_close_leg(leg, signal_id)
            raise RuntimeError(
                f"stop {order_id} of {leg.tradingsymbol} neither re-priced nor cancelled "
                f"(status {order.status if order else 'unknown'}); no second order sent"
            ) from exc
        if not self._real_fills:
            return price
        return await self._await_close_fill(order_id, leg)

    async def _await_close_fill(self, order_id: str, leg: OptionLeg) -> float | None:
        """The close order's real average fill. A close still working at the timeout is cancelled
        and raises (the leg stays open); None only when the broker will neither cancel it nor
        describe it, i.e. it is most likely done."""
        deadline = time.monotonic() + self._fill_timeout
        while time.monotonic() < deadline:
            try:
                reply = await self._broker.get_order_status(order_id)
            except Exception as exc:  # noqa: BLE001 -- the order is out; keep trying to read it
                _LOG.warning("leg_close_fill_unread order_id=%s err=%s", order_id, exc)
            else:
                if reply.status == "FILLED":
                    self.estimated_closes.discard(leg.tradingsymbol)
                    return float(reply.average_price)
                if reply.status in ("REJECTED", "CANCELLED"):
                    raise RuntimeError(
                        f"close of {leg.tradingsymbol} {reply.status}: {reply.rejection_reason}"
                    )
            await asyncio.sleep(self._poll_interval)
        cancelled = await self._cancel_leg(order_id)
        order = await self._read_order(order_id)
        if order is not None and order.status == "FILLED":
            self.estimated_closes.discard(leg.tradingsymbol)
            return float(order.average_price)
        if cancelled or (order is not None and order.status in ("CANCELLED", "REJECTED")):
            raise RuntimeError(
                f"close of {leg.tradingsymbol} not filled in {self._fill_timeout:.0f}s "
                f"({order.filled_quantity if order else '?'}/{leg.quantity}); order cancelled"
            )
        self.estimated_closes.add(leg.tradingsymbol)
        _LOG.warning(
            "leg_close_fill_unconfirmed symbol=%s order_id=%s — booked at quote until the sweep",
            leg.tradingsymbol,
            order_id,
        )
        return None

    async def _place_all(
        self, legs: list[OptionLeg], signal_id: str, tag: str
    ) -> tuple[list[LegFillState], tuple[OptionLeg, Exception] | None]:
        """Place legs one at a time; stop at the first one the broker refuses outright."""
        states: list[LegFillState] = []
        for leg in legs:
            try:
                order_id = await self._place_leg(leg, signal_id, tag)
            except Exception as exc:  # noqa: BLE001 -- the legs already sent must be unwound
                return states, (leg, exc)
            states.append(LegFillState(leg=leg, order_id=order_id))
        return states, None

    async def _unwind_refused(
        self, result: ExecutionResult, leg: OptionLeg, exc: Exception, signal_id: str
    ) -> ExecutionResult:
        """A leg order was refused (earlier: margin): cancel or buy back every leg already sent,
        shorts first. A wing stays on while a short it covers could not be bought back."""
        sent = result.income_legs + result.protection_legs
        try:
            await self._poll_until_filled(sent, self._fill_timeout)
        except Exception as perr:  # noqa: BLE001 -- unknown status: handled by the cancel below
            _LOG.error("leg_unwind_status_unread position_id=%s err=%s", result.position_id, perr)
        stuck: list[str] = []
        for state in sent:
            if state.rejected:
                continue
            symbol = state.leg.tradingsymbol
            try:
                await self._settle(state)
                if state.unknown:
                    stuck.append(symbol)
                elif not state.filled:
                    continue
                elif stuck and state.leg.direction == "BUY":
                    stuck.append(symbol)
                else:
                    await self._market_close_leg(state.leg, signal_id)
            except Exception as cerr:  # noqa: BLE001 -- keep unwinding the others
                _LOG.critical("leg_unwind_failed symbol=%s err=%s", symbol, cerr)
                stuck.append(symbol)

        if stuck:
            result.outcome = "PARTIAL_CLOSE_FAILED"
            action = (
                f"STILL OPEN at the broker and NOT managed by the agent: {', '.join(stuck)}. "
                "Close it by hand now."
            )
        elif any(s.filled for s in sent):
            result.outcome = "PARTIAL_EMERGENCY_CLOSED"
            action = "The legs already filled were bought back."
        else:
            result.outcome = "ALL_REJECTED"
            action = "Nothing was left open."
        _LOG.critical(
            "leg_order_refused position_id=%s symbol=%s outcome=%s err=%s",
            result.position_id,
            leg.tradingsymbol,
            result.outcome,
            exc,
        )
        from src.infrastructure import operator_alerts  # noqa: PLC0415

        operator_alerts.raise_alert(
            f"Options entry refused on {leg.tradingsymbol}: {exc}. {action} Check the broker: if "
            "the refused order shows there as placed, close it by hand.",
            source=f"options_entry_leg_refused:{result.position_id}",
            tier="CRITICAL",
        )
        return result

    async def execute_structure(
        self,
        protection_legs: list[OptionLeg],
        income_legs: list[OptionLeg],
        signal_id: str,
    ) -> ExecutionResult:
        """Protection-first submission (§9). Returns the execution outcome."""
        position_id = f"OPT-{uuid.uuid4().hex[:12].upper()}"
        _LOG.debug(
            "execute_structure_received position=%s signal=%s protection_legs=%d income_legs=%d",
            position_id,
            signal_id,
            len(protection_legs),
            len(income_legs),
        )
        result = ExecutionResult(position_id=position_id)

        protection_states, refused = await self._place_all(
            protection_legs, signal_id, "opt-protection"
        )
        result.protection_legs = protection_states
        if refused is not None:
            return await self._unwind_refused(result, *refused, signal_id)
        await self._poll_until_filled(protection_states, self._fill_timeout)
        for state in protection_states:
            await self._settle(state)

        if not all(s.filled and not s.partial for s in protection_states):
            stuck = await self._unwind(protection_states, signal_id)
            if stuck:
                result.outcome = "PARTIAL_CLOSE_FAILED"
                self._alert_unmanaged(
                    position_id,
                    f"entry abandoned but these wings may be OPEN at the broker and are NOT "
                    f"managed by the agent: {', '.join(stuck)}. Check and close by hand.",
                )
            elif all(s.rejected for s in protection_states):
                result.outcome = "ALL_REJECTED"
            else:
                result.outcome = "PARTIAL_EMERGENCY_CLOSED"
            _LOG.warning(
                "protection_legs_incomplete position_id=%s outcome=%s", position_id, result.outcome
            )
            return result

        income_states, refused = await self._place_all(income_legs, signal_id, "opt-income")
        result.income_legs = income_states
        if refused is not None:
            return await self._unwind_refused(result, *refused, signal_id)
        await self._poll_until_filled(income_states, self._fill_timeout)
        for state in income_states:
            await self._settle(state)

        # A short the broker will not describe is held as open: it gets a stop and a time exit,
        # and the broker sync drops it if it turns out never to have filled.
        unknown = [s for s in income_states if s.unknown]
        for state in unknown:
            state.filled = True
        if unknown:
            self._alert_unmanaged(
                position_id,
                f"fill of {', '.join(s.leg.tradingsymbol for s in unknown)} could not be "
                "confirmed; tracked as OPEN. Check the broker.",
            )

        if all(s.filled and not s.partial for s in income_states):
            result.outcome = "ALL_FILLED"
            _LOG.debug(
                "execute_structure_found position=%s outcome=ALL_FILLED protection_legs=%d "
                "income_legs=%d",
                position_id,
                len(protection_states),
                len(income_states),
            )
            return result

        if not any(s.filled for s in income_states):
            stuck = await self._unwind(protection_states, signal_id)
            result.outcome = "PARTIAL_CLOSE_FAILED" if stuck else "PARTIAL_EMERGENCY_CLOSED"
            if stuck:
                self._alert_unmanaged(
                    position_id,
                    f"no short filled and these wings could not be closed: {', '.join(stuck)}.",
                )
        else:
            result.outcome = "PARTIAL_DEGRADED"
        _LOG.warning(
            "income_legs_incomplete position_id=%s outcome=%s", position_id, result.outcome
        )
        return result

    async def roll_leg(
        self, old_leg: OptionLeg, new_leg: OptionLeg, signal_id: str
    ) -> OptionLeg | None:
        """Close ``old_leg`` at market, then open ``new_leg`` at market and
        confirm its fill (options_spec.md §10 adjustment — rolling a single
        income leg to a new strike). Unlike ``execute_structure``, closing an
        existing SHORT leg first only ever *reduces* obligation, so there is
        no naked-exposure window to guard here (the reverse order used for a
        fresh structure's protection-first rule does not apply).

        Returns the filled ``new_leg`` (with its actual order id recorded via
        polling) on success, or ``None`` if the new leg fails to fill — the
        caller is left with one fewer income leg for this cycle rather than a
        forced retry, since a missing short leg is strictly safer than a
        stuck one.
        """
        self.roll_exits[old_leg.tradingsymbol] = await self._market_close_leg(old_leg, signal_id)
        try:
            order_id = await self._place_leg(new_leg, signal_id, "opt-adjustment")
        except Exception as exc:  # noqa: BLE001 -- the old leg is closed and must still be booked
            _LOG.error("roll_leg_new_leg_refused position_id=%s err=%s", signal_id, exc)
            return None
        state = LegFillState(leg=new_leg, order_id=order_id)
        await self._poll_until_filled([state], self._fill_timeout)
        await self._settle(state)
        if state.unknown:
            self._alert_unmanaged(
                signal_id,
                f"roll into {new_leg.tradingsymbol} could not be confirmed; tracked as OPEN.",
            )
        elif not state.filled:
            _LOG.warning(
                "roll_leg_new_leg_unfilled position_id=%s symbol=%s",
                signal_id,
                new_leg.tradingsymbol,
            )
            return None
        return new_leg

    def mark_naked(self, position_id: str, detected_at: float | None = None) -> None:
        """Record a position as carrying naked short exposure — the watchdog
        acts on this dict. Used by partial-fill triage / restart recovery,
        not by the normal protection-first path (which never goes naked)."""
        self._naked_positions[position_id] = (
            detected_at if detected_at is not None else time.monotonic()
        )

    def clear_naked(self, position_id: str) -> None:
        self._naked_positions.pop(position_id, None)

    def naked_position_ids(self) -> list[str]:
        return list(self._naked_positions)

    async def naked_exposure_watchdog(
        self,
        close_callback: Any,
        *,
        stop: asyncio.Event,
        poll_seconds: float = _WATCHDOG_POLL_SECONDS,
    ) -> None:
        """HARD RULE: no naked short held > 60s. Bypasses all other gates —
        this is survival, not trading. ``close_callback(position_id)``
        performs the actual emergency market close."""
        while not stop.is_set():
            now = time.monotonic()
            for position_id, detected_at in list(self._naked_positions.items()):
                if now - detected_at > _NAKED_EXPOSURE_MAX_SECONDS:
                    lock = self.lock_for(position_id)
                    if not lock.locked():
                        async with lock:
                            if position_id in self._naked_positions:
                                await close_callback(position_id)
                                del self._naked_positions[position_id]
                                _LOG.critical(
                                    "naked_exposure_emergency_close position_id=%s", position_id
                                )
            await asyncio.sleep(poll_seconds)
