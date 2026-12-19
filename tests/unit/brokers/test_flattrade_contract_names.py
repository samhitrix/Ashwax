"""Kite tradingsymbols are the system's names; Flattrade's own must never leak out."""

from __future__ import annotations

from typing import Any

import pytest
from src.brokers.adapters.flattrade.client import FlattradeError
from src.brokers.adapters.flattrade.symbols import (
    FlattradeSymbols,
    ScripRow,
    kite_names,
)

from tests.unit.brokers.fixtures.flattrade_fakes import make_adapter, order_row


def _row(tsym: str, expiry: str, strike: str = "-0.01", option: str = "XX", **kw: str) -> ScripRow:
    kind = kw.get("kind", "FUTIDX" if option == "XX" else "OPTIDX")
    return ScripRow(
        kw.get("exch", "NFO"),
        tsym,
        "65",
        kw.get("name", "NIFTY"),
        tsym,
        kind,
        expiry,
        strike,
        option,
    )


def _opt(tsym: str, expiry: str, strike: str, option: str = "CE") -> ScripRow:
    return _row(tsym, expiry, strike, option)


def test_weekly_option_uses_the_month_code_and_day() -> None:
    rows = [
        _opt("w", "15-DEC-2026", "25950.00"),
        _opt("m", "29-DEC-2026", "25950.00"),
        _row("f", "29-DEC-2026"),
    ]
    assert kite_names(rows) == {
        "w": "NIFTY26D1525950CE",
        "m": "NIFTY26DEC25950CE",
        "f": "NIFTY26DECFUT",
    }


@pytest.mark.parametrize(
    ("expiry", "code"),
    [("06-OCT-2026", "O06"), ("03-NOV-2026", "N03"), ("05-JAN-2027", "105")],
)
def test_weekly_month_codes(expiry: str, code: str) -> None:
    month, year = expiry[3:6], expiry[-2:]
    rows = [_opt("w", expiry, "100.00"), _row("f", f"26-{month}-20{year}")]
    assert kite_names(rows)["w"] == f"NIFTY{year}{code}100CE"


def test_a_half_rupee_strike_keeps_its_decimal() -> None:
    rows = [_opt("p", "29-DEC-2026", "292.50", "PE"), _row("f", "29-DEC-2026")]
    assert kite_names(rows)["p"] == "NIFTY26DEC292.5PE"


def test_without_a_future_only_the_last_week_of_the_month_is_monthly() -> None:
    rows = [_opt("early", "07-JAN-2027", "100.00"), _opt("last", "28-JAN-2027", "100.00")]
    assert kite_names(rows[:1]) == {"early": "NIFTY27107100CE"}
    assert kite_names(rows)["last"] == "NIFTY27JAN100CE"


def test_a_holiday_shifted_far_expiry_is_still_monthly() -> None:
    """Christmas pulls the Dec-2029 expiry to the 24th, seven days before month end."""
    rows = [_opt("early", "04-DEC-2029", "100.00"), _opt("moved", "24-DEC-2029", "100.00")]
    assert kite_names(rows) == {"early": "NIFTY29D04100CE", "moved": "NIFTY29DEC100CE"}


_BFO = (
    "Exchange,Token,Lotsize,Symbol,Tradingsymbol,Instrument,Expiry,Strike,Optiontype\n"
    "BFO,900001,20,SENSEX,SENSEX26D1783800CE,OPTIDX,17-DEC-2026,83800,CE\n"
)
_NFO = (
    "Exchange,Token,Lotsize,Symbol,Tradingsymbol,Instrument,Expiry,Strike,Optiontype\n"
    "NFO,500001,65,NIFTY,NIFTY15DEC26C25950,OPTIDX,15-DEC-2026,25950.00,CE\n"
    "NFO,500002,65,NIFTY,NIFTY29DEC26F,FUTIDX,29-DEC-2026,-0.01,XX\n"
)
_HEADER = _NFO.split("\n")[0] + "\n"


def _loaded() -> FlattradeSymbols:
    async def fetch(url: str) -> str:
        name = url.rsplit("/", 1)[-1]
        return {"Nfo_Index_Derivatives.csv": _NFO, "Bfo_Index_Derivatives.csv": _BFO}.get(
            name, _HEADER
        )

    return FlattradeSymbols(fetch_text=fetch)


@pytest.mark.parametrize(
    ("asked", "exchange", "token", "tsym"),
    [
        ("NFO:NIFTY26D1525950CE", "NFO", "500001", "NIFTY15DEC26C25950"),
        ("NFO:NIFTY15DEC26C25950", "NFO", "500001", "NIFTY15DEC26C25950"),
        ("BFO:SENSEX26D1783800CE", "BFO", "900001", "SENSEX26D1783800CE"),
    ],
)
async def test_resolve_accepts_the_kite_name(
    asked: str, exchange: str, token: str, tsym: str
) -> None:
    assert await _loaded().resolve(asked) == (token, exchange, tsym)


async def test_names_come_back_the_way_kite_spells_them() -> None:
    symbols = _loaded()
    await symbols.load("NFO")
    assert symbols.canonical("NFO", "NIFTY15DEC26C25950") == "NIFTY26D1525950CE"
    assert symbols.canonical("NFO", "NIFTY29DEC26F") == "NIFTY26DECFUT"
    assert [i.symbol for i in await symbols.instruments("NFO")] == [
        "NIFTY26D1525950CE",
        "NIFTY26DECFUT",
    ]


def _nfo(**kw: Any) -> dict[str, Any]:
    # NIFTY29DEC26P21050 is in the shared sample file with a 29-DEC future-less month.
    return {"exch": "NFO", "tsym": "NIFTY29DEC26P21050", "token": "62354", **kw}


async def test_positions_orders_and_trades_use_kite_names() -> None:
    book = order_row(**_nfo(norenordno="1"))
    position = {"stat": "Ok", "prd": "M", "netqty": "65", "netavgprc": "1", "lp": "1", **_nfo()}
    adapter, _, _ = make_adapter(
        {"PositionBook": [position], "OrderBook": [book], "TradeBook": [book]}
    )
    (p,) = await adapter.get_positions()
    (o,) = await adapter.get_all_orders()
    assert p.symbol == o.symbol == "NIFTY26DEC21050PE"


async def test_a_derivative_book_is_not_returned_under_unknown_names() -> None:
    position = {"stat": "Ok", "prd": "M", "netqty": "65", "netavgprc": "1", "lp": "1"}
    adapter, _, _ = make_adapter(
        {"PositionBook": [{**position, "exch": "BFO", "tsym": "X", "token": "1"}]}
    )

    async def unavailable(exchange: str = "NSE") -> int:
        return 0

    adapter._symbols.load = unavailable  # type: ignore[method-assign]
    with pytest.raises(FlattradeError, match="BFO"):
        await adapter.get_positions()
