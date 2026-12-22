"""Kite WebSocket quote cache: when a price may be served from the feed and when it must fall back to REST.
All symbols, tokens and prices are made up."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from src.market_data.kite_ticker import ANCHOR, KiteFeed, canonical

TOKENS = {ANCHOR: 1, "NFO:TESTOPT1": 11, "NFO:TESTOPT2": 12, "NSE:TESTEQ": 21}


class _FakeTicker:
    MODE_QUOTE = "quote"
    MODE_LTP = "ltp"

    def __init__(self, key: str, token: str) -> None:
        self.subscribed: list[int] = []
        self.modes: list[tuple[str, list[int]]] = []
        self.connected = False
        self.closed = False

    def connect(self, threaded: bool = True) -> None:
        self.connected = True

    def subscribe(self, toks: list[int]) -> None:
        self.subscribed += toks

    def set_mode(self, mode: str, toks: list[int]) -> None:
        self.modes.append((mode, toks))

    def close(self) -> None:
        self.closed = True

    def stop(self) -> None:
        pass


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _feed(
    clock: _Clock | None = None, max_symbols: int = 1500
) -> tuple[KiteFeed, _FakeTicker, _Clock]:
    clock = clock or _Clock()
    made: list[_FakeTicker] = []

    def factory(k: str, t: str) -> _FakeTicker:
        made.append(_FakeTicker(k, t))
        return made[-1]

    f = KiteFeed(
        "key",
        "tok",
        lambda: dict(TOKENS),
        max_symbols=max_symbols,
        ticker_factory=factory,
        clock=clock,
    )
    f.start()
    return f, made[0], clock


def _tick(token: int, price: float, ex: datetime | None = None) -> dict[str, Any]:
    d: dict[str, Any] = {"instrument_token": token, "last_price": price}
    if ex:
        d["exchange_timestamp"] = ex
    return d


def test_canonical_prefixes_bare_symbols_with_nse() -> None:
    assert canonical("TESTEQ") == "NSE:TESTEQ"
    assert canonical("NFO:TESTOPT1") == "NFO:TESTOPT1"


def test_nothing_is_served_before_connect_or_without_a_healthy_tick() -> None:
    f, t, clock = _feed()
    f.want(["NFO:TESTOPT1"])
    f.seed("NFO:TESTOPT1", 100.0)
    assert f.price("NFO:TESTOPT1") is None  # not connected yet
    f._on_connect(None)
    assert f.price("NFO:TESTOPT1") is None  # connected but no tick has proven the socket alive


def test_served_from_feed_after_a_tick_and_ticks_update_the_value() -> None:
    f, t, clock = _feed()
    f.want(["NFO:TESTOPT1"])
    f._on_connect(None)
    f.seed("NFO:TESTOPT1", 100.0)
    f._on_ticks(None, [_tick(1, 25000.0)])  # anchor tick: the socket is alive
    assert f.price("NFO:TESTOPT1") == 100.0  # silent leg: unchanged value is still current
    f._on_ticks(None, [_tick(11, 103.5)])
    assert f.price("NFO:TESTOPT1") == 103.5


def test_a_seed_never_overwrites_a_tick() -> None:
    f, t, clock = _feed()
    f.want(["NFO:TESTOPT1"])
    f._on_connect(None)
    f._on_ticks(None, [_tick(11, 110.0)])
    f.seed("NFO:TESTOPT1", 99.0)
    assert f.price("NFO:TESTOPT1") == 110.0


def test_feed_going_quiet_falls_back_to_rest() -> None:
    f, t, clock = _feed()
    f.want(["NFO:TESTOPT1"])
    f._on_connect(None)
    f._on_ticks(None, [_tick(1, 25000.0), _tick(11, 100.0)])
    assert f.price("NFO:TESTOPT1") == 100.0
    clock.t += 6.0  # no tick of any instrument for 6 s: the socket is not trusted
    assert f.price("NFO:TESTOPT1") is None


def test_disconnect_clears_the_cache_and_reconnect_starts_empty() -> None:
    f, t, clock = _feed()
    f.want(["NFO:TESTOPT1"])
    f._on_connect(None)
    f._on_ticks(None, [_tick(1, 25000.0), _tick(11, 100.0)])
    f._on_down(None, 1006, "lost")
    assert f.price("NFO:TESTOPT1") is None
    f._on_connect(None)
    f._on_ticks(None, [_tick(1, 25001.0)])
    assert (
        f.price("NFO:TESTOPT1") is None
    )  # may have missed ticks while down: needs a fresh REST seed
    assert t.subscribed.count(11) == 2  # resubscribed after the reconnect


def test_want_subscribes_new_symbols_once_and_the_anchor_always() -> None:
    f, t, clock = _feed()
    f._on_connect(None)
    assert 1 in t.subscribed  # anchor
    f.want(["NFO:TESTOPT1", "NFO:TESTOPT1", "TESTEQ"])
    f.want(["NFO:TESTOPT1"])
    assert sorted(t.subscribed) == [1, 11, 21]
    assert t.modes[-1][0] == "quote"


def test_unknown_symbols_are_ignored_not_fatal() -> None:
    f, t, clock = _feed()
    f._on_connect(None)
    f.want(["NFO:NOSUCH"])
    assert f.price("NFO:NOSUCH") is None


def test_symbol_cap() -> None:
    f, t, clock = _feed(max_symbols=2)
    f._on_connect(None)  # anchor takes 1 slot
    f.want(["NFO:TESTOPT1", "NFO:TESTOPT2"])
    assert len(t.subscribed) == 2  # anchor + one; the rest stay on REST


def test_token_loader_failure_leaves_rest_in_charge() -> None:
    def boom() -> dict[str, int]:
        raise RuntimeError("dump down")

    f = KiteFeed("k", "t", boom, ticker_factory=lambda k, tk: _FakeTicker(k, tk))
    f.start()
    f._on_connect(None)
    f.want(["NFO:TESTOPT1"])
    assert f.price("NFO:TESTOPT1") is None


def test_snapshot_reports_share_and_lag_then_resets() -> None:
    f, t, clock = _feed()
    f.want(["NFO:TESTOPT1"])
    f._on_connect(None)
    f._on_ticks(None, [_tick(1, 25000.0, datetime.now())])
    f.seed("NFO:TESTOPT1", 100.0)
    f.price("NFO:TESTOPT1")
    f.count_rest(1)
    snap = f.snapshot()
    assert snap["connected"] and snap["ws_share"] == 0.5 and snap["lag_p50_s"] is not None
    assert f.snapshot()["ws_share"] is None


def test_update_token_reconnects_once() -> None:
    f, t, clock = _feed()
    f.update_token("tok")  # same token: nothing
    assert not t.closed
    f.update_token("new")
    assert t.closed


@pytest.mark.parametrize("n", [0])
def test_price_of_unwanted_symbol_is_none(n: int) -> None:
    f, t, clock = _feed()
    f._on_connect(None)
    f._on_ticks(None, [_tick(1, 1.0)])
    assert f.price("NFO:TESTOPT2") is None
