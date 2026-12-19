"""Swing sector-exposure cap inputs: one NSE industry per stock, summed per mode, swing only.

Before earlier the sector map held ~30 large caps (most traded mid-caps resolved to "" so the
cap never bound) and exposure was summed across paper+live and swing+intraday together."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from src import orchestrator as orch
from src.market_data.sector_constituents import parse_industry_csv

_CSV = (
    "Company Name,Industry,Symbol,Series,ISIN Code\n"
    "Alpha Pharma Ltd,Healthcare,ALPHAPH,EQ,X1\n"
    "Beta Labs Ltd,Healthcare,BETALAB,EQ,X2\n"
    "Gamma Bank Ltd,Financial Services,GAMMABK,EQ,X3\n"
    "Dummy,Healthcare,DUMMYX1,EQ,X4\n"
)


def test_one_industry_per_stock_and_placeholders_dropped() -> None:
    m = parse_industry_csv(_CSV)
    assert m == {"ALPHAPH": "Healthcare", "BETALAB": "Healthcare", "GAMMABK": "Financial Services"}


def test_a_csv_without_the_industry_column_is_refused_not_emptied() -> None:
    with pytest.raises(ValueError):
        parse_industry_csv("Company Name,Symbol\nAlpha,ALPHAPH\n")


def test_resolve_sector_prefers_the_industry_map(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orch, "_INDUSTRY_MAP", parse_industry_csv(_CSV))
    assert orch._resolve_sector("NSE:ALPHAPH") == orch._resolve_sector("BETALAB") == "Healthcare"
    assert orch._resolve_sector("UNKNOWNX") == ""


def _pos(sym: str, qty: int, px: float, product: str = "CNC") -> SimpleNamespace:
    return SimpleNamespace(symbol=sym, quantity=qty, fill_price=px, product=product)


def test_swing_exposure_is_keyed_by_mode_and_skips_intraday(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(orch, "_INDUSTRY_MAP", parse_industry_csv(_CSV))
    totals: dict[str, float] = {}
    orch._add_swing_sector_exposure(
        totals, "paper", [_pos("NSE:ALPHAPH", 10, 100.0), _pos("BETALAB", 5, 200.0)]
    )
    orch._add_swing_sector_exposure(
        totals, "live", [_pos("GAMMABK", 1, 50.0), _pos("ALPHAPH", 99, 100.0, product="MIS")]
    )
    assert totals == {"paper:swing:Healthcare": 2000.0, "live:swing:Financial Services": 50.0}
