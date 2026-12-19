"""Kite-shaped quotes (with the previous close) and the BSE cash segment."""

from __future__ import annotations

from typing import Any

import pytest
from src.brokers.adapters.flattrade.symbols import FlattradeSymbols

from tests.unit.brokers.fixtures.flattrade_fakes import make_adapter, quote

_BSE = (
    "Exchange,Token,Lotsize,Symbol,Tradingsymbol,Instrument,Expiry,Strike,Optiontype\n"
    "BSE,1,1,SENSEX,SENSEX,UNDIND,,0,\n"
    "BSE,500325,1,RELIANCE,RELIANCE,A,,0,\n"
)


@pytest.mark.parametrize(("asked", "token"), [("BSE:SENSEX", "1"), ("BSE:RELIANCE", "500325")])
async def test_bse_index_and_shares_resolve(asked: str, token: str) -> None:
    async def fetch(url: str) -> str:
        assert url.endswith("BSE_Equity.csv")
        return _BSE

    assert (await FlattradeSymbols(fetch_text=fetch).resolve(asked)).token == token


async def test_get_quote_is_shaped_like_kites() -> None:
    reply: dict[str, Any] = quote("101.50", o="99.00", h="102.00", l="98.00", c="100.00", v="1500")
    adapter, _, _ = make_adapter({"GetQuotes": reply})
    out = await adapter.get_quote(["RELIANCE", "NSE:RELIANCE"])
    assert set(out) == {"RELIANCE", "NSE:RELIANCE"}
    assert out["RELIANCE"] == {
        "last_price": 101.5,
        "ohlc": {"open": 99.0, "high": 102.0, "low": 98.0, "close": 100.0},
        "volume": 1500,
        "oi": 0,
    }


async def test_a_quote_without_a_previous_close_has_no_ohlc() -> None:
    adapter, _, _ = make_adapter({"GetQuotes": quote("101.50")})
    assert "ohlc" not in (await adapter.get_quote(["RELIANCE"]))["RELIANCE"]
