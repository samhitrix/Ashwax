"""Flattrade's published card (flattrade.in/charges, read earlier)."""

from __future__ import annotations

from src.risk.real_pnl import rates


def test_flattrade_has_no_brokerage_and_its_own_demat_fee() -> None:
    equity, options = rates("equity", "flattrade"), rates("options", "flattrade")
    assert equity["brokerage_flat"] == equity["brokerage_max_pct"] == 0.0
    assert options["brokerage_flat"] == 0.0
    assert equity["dp_charge_per_scrip"] == 23.6  # Rs20 + 18% GST
    assert equity["exchange_pct"] == 0.0000307
    kite = rates("options", "kite")
    for statutory in ("stt_sell_pct", "exchange_pct", "exchange_pct_bse", "stamp_buy_pct"):
        assert options[statutory] == kite[statutory]
