"""Anything the engine can ask of Kite it can ask of Flattrade."""

from __future__ import annotations

import inspect

import pytest
from src.brokers.adapters.flattrade.adapter import FlattradeAdapter
from src.brokers.adapters.flattrade.symbols import SCRIP_MASTER_FILES
from src.brokers.adapters.kite.adapter import KiteAdapter

# Kite-only by design: the engine uses it only if present and otherwise calls get_ltp.
_OPTIONAL = {"priority_ltp"}


def _public(cls: type) -> set[str]:
    return {n for n, _ in inspect.getmembers(cls, callable) if not n.startswith("_")}


def test_no_kite_method_is_missing() -> None:
    assert _public(KiteAdapter) - _public(FlattradeAdapter) <= _OPTIONAL


@pytest.mark.parametrize("exchange", ["NSE", "BSE", "NFO", "BFO"])
def test_every_traded_segment_has_an_instrument_list(exchange: str) -> None:
    assert SCRIP_MASTER_FILES[exchange]
