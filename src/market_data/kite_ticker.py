"""Kite WebSocket quote cache: prices pushed by the exchange feed instead of polled one REST call a second.

Why (audit): nothing in the engine used a broker WebSocket. Every price was a REST ``ltp`` call through a
1 request/second lane, straddle stops looked every 10 s and the desk's vertical exits every 5 minutes.

How it plugs in (no strategy call-site changes): ``KiteAdapter._ltp`` asks ``price(symbol)`` first. A symbol is served from
the cache only when ALL hold, else the caller gets the same REST call as before:
  * the feed is connected and has had a tick in the last ``HEALTHY_WITHIN_S`` seconds (Kite pushes a tick only when
    the instrument's data CHANGES, so an unchanged far-out-of-the-money leg is legitimately silent; the always-on
    index anchor proves the socket itself is alive),
  * the symbol is subscribed and has a value since the last (re)connect (a REST read seeds it, ticks then update it).
Any disconnect clears the cache, so nothing stale survives a gap. Kite limits: 3000 instruments per connection and
3 connections per API key; ``max_symbols`` keeps well under the first.

Honest numbers: network round trip alone is tens of milliseconds and exchange timestamps have 1 s resolution, so this is a
sub-second feed, not microseconds. ``snapshot()`` reports the measured lag (receive time minus exchange timestamp) and
the share of reads served from the feed, logged every minute by the adapter.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from typing import Any

_LOG = logging.getLogger(__name__)  # "src.market_data.kite_ticker"

ANCHOR = "NSE:NIFTY 50"  # always subscribed: its ticks prove the socket is alive
HEALTHY_WITHIN_S = 5.0
MAX_LAG_SAMPLES = 2000


def canonical(symbol: str) -> str:
    """ "EXCH:SYMBOL" -- a bare symbol is NSE, exactly as KiteAdapter._ltp treats it."""
    return symbol if ":" in symbol else f"NSE:{symbol}"


class KiteFeed:
    """One KiteTicker connection feeding a price cache. Thread-safe: ticks arrive on the ticker's own thread."""

    def __init__(
        self,
        api_key: str,
        access_token: str,
        token_loader: Callable[[], dict[str, int]],
        *,
        max_symbols: int = 1500,
        mode: str = "quote",
        ticker_factory: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api_key = api_key
        self._token = access_token
        self._token_loader = token_loader
        self._max = max_symbols
        self._mode = mode
        self._factory = ticker_factory
        self._clock = clock
        self._lock = threading.RLock()
        self._tokens: dict[str, int] = {}  # canonical symbol -> instrument token
        self._tokens_at = 0.0
        self._sym_of: dict[int, str] = {}
        self._subscribed: set[str] = set()
        self._wanted: dict[str, float] = {}  # canonical symbol -> last time a caller asked for it
        self._cache: dict[str, float] = {}
        self._connected = False
        self._last_tick = 0.0
        self._ticker: Any = None
        self._lags: deque[float] = deque(maxlen=MAX_LAG_SAMPLES)
        self.served_ws = 0
        self.served_rest = 0
        self.ticks = 0

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        with self._lock:
            if self._ticker is not None:
                return
            factory = self._factory
            if factory is None:
                from kiteconnect import KiteTicker  # noqa: PLC0415

                factory = KiteTicker
            t = factory(self._api_key, self._token)
            t.on_ticks = self._on_ticks
            t.on_connect = self._on_connect
            t.on_close = self._on_down
            t.on_error = self._on_down
            t.on_noreconnect = self._on_down
            self._ticker = t
        self._ensure_tokens(
            [ANCHOR]
        )  # the anchor must be subscribable at connect (blocking: call off the event loop)
        t.connect(threaded=True)  # twisted thread; never blocks the event loop
        _LOG.info("kite_ws_started max_symbols=%d mode=%s", self._max, self._mode)

    def stop(self) -> None:
        with self._lock:
            t, self._ticker = self._ticker, None
            self._connected = False
            self._cache.clear()
        if t is not None:
            try:
                t.close()
                t.stop()
            except Exception as exc:  # noqa: BLE001 -- shutting down
                _LOG.debug("kite_ws_stop_err err=%s", exc)

    def update_token(self, token: str) -> None:
        """The daily access-token rotation: reconnect on the new token (the cache is cleared with the old socket)."""
        if token == self._token:
            return
        self._token = token
        if self._ticker is not None:
            self.stop()
            self.start()

    # ------------------------------------------------------------------ reads (any thread)
    def healthy(self) -> bool:
        with self._lock:
            return self._connected and (self._clock() - self._last_tick) < HEALTHY_WITHIN_S

    def price(self, symbol: str) -> float | None:
        """The cached price when the feed is healthy and ``symbol`` has a value since the last connect, else None."""
        sym = canonical(symbol)
        with self._lock:
            if not (self._connected and (self._clock() - self._last_tick) < HEALTHY_WITHIN_S):
                return None
            self._wanted[sym] = self._clock()
            p = self._cache.get(sym)
            if p is not None:
                self.served_ws += 1
            return p

    def count_rest(self, n: int) -> None:
        with self._lock:
            self.served_rest += n

    # ------------------------------------------------------------------ writes
    def seed(self, symbol: str, price: float) -> None:
        """A REST read gives a symbol its first value; later ticks overwrite it, a seed never overwrites a tick."""
        with self._lock:
            self._cache.setdefault(canonical(symbol), float(price))

    def want(self, symbols: list[str]) -> None:
        """Subscribe symbols not yet on the feed (blocking: may load the instrument dump once; call off the event loop)."""
        syms = list(dict.fromkeys(canonical(s) for s in symbols))
        now = self._clock()
        with self._lock:
            for s in syms:
                self._wanted[s] = now
            fresh = [s for s in syms if s not in self._subscribed]
        if not fresh:
            return
        self._ensure_tokens(fresh)
        with self._lock:
            known = [s for s in fresh if s in self._tokens]
            room = self._max - len(self._subscribed)
            take = known[: max(room, 0)]
            if len(known) > len(take):
                _LOG.warning(
                    "kite_ws_symbol_cap max=%d dropped=%d", self._max, len(known) - len(take)
                )
            toks = [self._tokens[s] for s in take]
            for s in take:
                self._subscribed.add(s)
                self._sym_of[self._tokens[s]] = s
            t, up = self._ticker, self._connected
        if toks and t is not None and up:
            self._subscribe(t, toks)

    # ------------------------------------------------------------------ internals
    def _ensure_tokens(self, need: list[str]) -> None:
        """Load the instrument dump when a needed symbol is unknown (at most once per 10 minutes)."""
        with self._lock:
            missing = [s for s in need if s not in self._tokens]
            stale = self._clock() - self._tokens_at > 600.0
        if missing and (stale or not self._tokens):
            try:
                loaded = self._token_loader()
            except Exception as exc:  # noqa: BLE001 -- REST keeps working without the feed
                _LOG.warning("kite_ws_token_load_failed err=%s", exc)
                return
            with self._lock:
                self._tokens.update(loaded)
                self._tokens_at = self._clock()

    def _subscribe(self, t: Any, toks: list[int]) -> None:
        try:
            t.subscribe(toks)
            t.set_mode(getattr(t, f"MODE_{self._mode.upper()}", self._mode), toks)
        except Exception as exc:  # noqa: BLE001 -- the cache just stays empty; REST serves
            _LOG.warning("kite_ws_subscribe_failed n=%d err=%s", len(toks), exc)

    def _on_connect(self, ws: Any, response: Any = None) -> None:
        with self._lock:
            self._connected = True
            self._cache.clear()  # anything cached before this connect may have missed ticks
            self._last_tick = 0.0
            wanted = [s for s in self._wanted if s in self._tokens][: self._max]
            self._subscribed.clear()
            self._sym_of.clear()
            for s in [ANCHOR, *wanted]:
                if s in self._tokens:
                    self._subscribed.add(s)
                    self._sym_of[self._tokens[s]] = s
            toks = [self._tokens[s] for s in self._subscribed]
            t = self._ticker
        _LOG.info("kite_ws_connected subscribed=%d", len(toks))
        if toks and t is not None:
            self._subscribe(t, toks)

    def _on_down(self, ws: Any, *args: Any) -> None:
        with self._lock:
            was, self._connected = self._connected, False
            self._cache.clear()
        if was:
            _LOG.warning("kite_ws_down detail=%s -- reads fall back to REST", args[:2])

    def _on_ticks(self, ws: Any, ticks: list[dict[str, Any]]) -> None:
        recv = self._clock()
        wall = datetime.now()
        with self._lock:
            self._last_tick = recv
            for tk in ticks:
                tok = tk.get("instrument_token")
                sym = self._sym_of.get(tok) if isinstance(tok, int) else None
                price = tk.get("last_price")
                if sym is None or price is None:
                    continue
                self._cache[sym] = float(price)
                self.ticks += 1
                ex = tk.get("exchange_timestamp")
                if isinstance(ex, datetime):
                    lag = (wall - ex.replace(tzinfo=None)).total_seconds()
                    if (
                        -2.0 < lag < 60.0
                    ):  # exchange stamps are whole seconds; clock skew can make it tiny-negative
                        self._lags.append(max(lag, 0.0))

    # ------------------------------------------------------------------ reporting
    def snapshot(self) -> dict[str, Any]:
        """Counters for the once-a-minute log line and /api/ws_health."""
        with self._lock:
            lags = sorted(self._lags)
            n = self.served_ws + self.served_rest
            out = {
                "connected": self._connected,
                "subscribed": len(self._subscribed),
                "cached": len(self._cache),
                "ticks": self.ticks,
                "served_ws": self.served_ws,
                "served_rest": self.served_rest,
                "ws_share": round(self.served_ws / n, 3) if n else None,
                "lag_p50_s": round(lags[len(lags) // 2], 3) if lags else None,
                "lag_p95_s": round(lags[int(len(lags) * 0.95)], 3) if lags else None,
            }
            self.served_ws = self.served_rest = self.ticks = 0
            self._lags.clear()
        return out
