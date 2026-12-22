"""KiteAdapter._ltp with the WebSocket quote cache attached: served from the feed when it can, REST for the rest,
unchanged when no feed is attached. Symbols and prices are made up."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from src.brokers.adapters.kite.adapter import KiteAdapter
from src.brokers.adapters.kite.auth import KiteAuth


class _Feed:
    def __init__(self, cached: dict[str, float]) -> None:
        self.cached = cached
        self.seeded: dict[str, float] = {}
        self.rest = 0
        self.wanted: list[str] = []
        self.token = None

    def price(self, s: str) -> float | None:
        return self.cached.get(s)

    def seed(self, s: str, p: float) -> None:
        self.seeded[s] = p

    def count_rest(self, n: int) -> None:
        self.rest += n

    def want(self, symbols: list[str]) -> None:
        self.wanted += symbols

    def snapshot(self) -> dict[str, Any]:
        return {}

    def update_token(self, token: str) -> None:
        self.token = token


def _adapter(rest: dict[str, float]) -> tuple[KiteAdapter, MagicMock]:
    a = KiteAdapter(KiteAuth(api_key="k", api_secret="s", user_id="U"))
    kite = MagicMock()
    kite.ltp.side_effect = lambda q: {s: {"last_price": rest[s]} for s in q if s in rest}
    a._auth._kite = kite
    return a, kite


async def test_without_a_feed_every_symbol_is_a_rest_call() -> None:
    a, kite = _adapter({"NFO:TESTOPT1": 100.0, "NSE:TESTEQ": 50.0})
    assert await a.get_ltp(["NFO:TESTOPT1", "TESTEQ"]) == {"NFO:TESTOPT1": 100.0, "TESTEQ": 50.0}
    kite.ltp.assert_called_once()


async def test_symbols_in_the_cache_skip_rest_and_keep_the_callers_key() -> None:
    a, kite = _adapter({"NSE:TESTEQ": 50.0})
    a._feed = _Feed({"NFO:TESTOPT1": 101.5})
    out = await a.get_ltp(["NFO:TESTOPT1", "TESTEQ"])
    assert out == {"NFO:TESTOPT1": 101.5, "TESTEQ": 50.0}
    assert kite.ltp.call_args.args[0] == ["NSE:TESTEQ"]  # only the cache miss went to REST
    assert a._feed.seeded == {"NSE:TESTEQ": 50.0}  # and it now seeds the cache
    assert a._feed.rest == 1


async def test_everything_cached_makes_no_rest_call_at_all() -> None:
    a, kite = _adapter({})
    a._feed = _Feed({"NFO:TESTOPT1": 101.5})
    assert await a.priority_ltp(["NFO:TESTOPT1"]) == {"NFO:TESTOPT1": 101.5}
    kite.ltp.assert_not_called()


async def test_a_feed_fault_after_the_read_never_loses_the_price() -> None:
    a, kite = _adapter({"NSE:TESTEQ": 50.0})
    feed = _Feed({})
    feed.seed = MagicMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
    a._feed = feed
    assert await a.get_ltp(["TESTEQ"]) == {"TESTEQ": 50.0}


def test_token_rotation_reaches_the_feed() -> None:
    a, _ = _adapter({})
    a._feed = _Feed({})
    a.set_access_token("new-token")
    assert a._feed.token == "new-token"
